from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, Signal
from PySide6.QtGui import QImage, QPageSize, QPainter
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo


def preview_page(path: Path, index: int, scale: float) -> tuple[QImage, int]:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    try:
        count = len(document)
    finally:
        document.close()
    return pdf_image(path, scale, index), count


class DocumentSignals(QObject):
    finished = Signal(object, object, str)


class DocumentJob(QRunnable):
    def __init__(self, request, run):
        super().__init__()
        self.request = request
        self.work = run
        self.signals = DocumentSignals()

    def run(self) -> None:
        try:
            result = self.work()
        except Exception as error:
            self.signals.finished.emit(self.request, None, str(error))
        else:
            self.signals.finished.emit(self.request, result, "")


def pdf_image(path: Path, scale: float = 1.35, index: int = 0) -> QImage:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        page = document[index]
        try:
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil().convert("RGB")
                width, height = image.size
                return QImage(image.tobytes(), width, height, width * 3, QImage.Format.Format_RGB888).copy()
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        document.close()


def paint_print_job(path: Path, printer: QPrinter) -> bool:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    try:
        pages = len(document)
    finally:
        document.close()
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    painter = QPainter()
    if not painter.begin(printer):
        return False
    submitted = False
    try:
        for index in range(pages):
            if index and not printer.newPage():
                break
            image = pdf_image(path, 2.0, index)
            painter.save()
            viewport = painter.viewport()
            size = image.size().scaled(viewport.size(), Qt.AspectRatioMode.KeepAspectRatio)
            painter.setViewport(viewport.x(), viewport.y(), size.width(), size.height())
            painter.setWindow(image.rect())
            painter.drawImage(0, 0, image)
            painter.restore()
        else:
            submitted = pages > 0
    finally:
        ended = painter.end()
    return submitted and ended and printer.printerState() not in {QPrinter.PrinterState.Error, QPrinter.PrinterState.Aborted}


def print_pdf(path: Path, printer: QPrinter | None = None) -> str:
    if printer is None:
        device = QPrinterInfo.defaultPrinter()
        if device.isNull():
            return "No default Windows printer is available. The handover PDF was saved locally."
        name = device.printerName()
        if any(token in name.casefold() for token in ("microsoft print to pdf", "microsoft xps", "onenote", "fax")):
            return f"Default printer is {name}. Your handover PDF is already saved locally."
        if device.state() == QPrinter.PrinterState.Error:
            return f"Default printer {name} is offline or unavailable. The handover PDF was saved locally."
        printer = QPrinter(device, QPrinter.PrinterMode.ScreenResolution)
        printer.setResolution(300)
    printer.setDocName("SecVerse handover")
    if not paint_print_job(path, printer):
        return "The printer reported a failure. The PDF was saved locally."
    selected = printer.printerName() or "the selected Windows printer"
    return f"Handover submitted to {selected}."
