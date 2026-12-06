import sys, os, json, sqlite3, threading, urllib.parse, urllib.request, re
from pathlib import Path
from PySide6.QtCore import Qt, QRect, Signal, QObject
from PySide6.QtGui import QPainter, QColor, QPen, QFont, QGuiApplication, QPixmap, QImage
from PySide6.QtWidgets import (QApplication, QWidget, QMainWindow, QLabel, QPushButton,
    QVBoxLayout, QHBoxLayout, QTextEdit, QComboBox, QSystemTrayIcon, QMenu, QMessageBox)
from pynput import mouse
import keyboard
import pytesseract
from PIL import Image

# Tesseract is bundled beside the application by the GitHub Actions build.
if getattr(sys, "frozen", False):
    bundle_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    bundled_tesseract = bundle_dir / "Tesseract-OCR" / "tesseract.exe"
    if bundled_tesseract.exists():
        pytesseract.pytesseract.tesseract_cmd = str(bundled_tesseract)
        os.environ["TESSDATA_PREFIX"] = str(bundle_dir / "Tesseract-OCR" / "tessdata")

APP_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "LingoOverlay"
APP_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = APP_DIR / "words.db"

def db():
    c = sqlite3.connect(DB_PATH)
    c.execute("CREATE TABLE IF NOT EXISTS words (id INTEGER PRIMARY KEY, word TEXT UNIQUE, translation TEXT, created DATETIME DEFAULT CURRENT_TIMESTAMP)")
    c.commit()
    return c

def translate(text, target="ru"):
    # Uses MyMemory's public endpoint. Availability and request limits are controlled by the provider.
    params = urllib.parse.urlencode({"q": text[:4500], "langpair": f"en|{target}"})
    req = urllib.request.Request("https://api.mymemory.translated.net/get?" + params,
                                 headers={"User-Agent": "LingoOverlay/1.0"})
    with urllib.request.urlopen(req, timeout=12) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data.get("responseData", {}).get("translatedText", "Перевод не найден.")

def lookup(word):
    req = urllib.request.Request("https://api.dictionaryapi.dev/api/v2/entries/en/" + urllib.parse.quote(word),
                                 headers={"User-Agent": "LingoOverlay/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.loads(r.read().decode("utf-8"))
    entry = data[0]
    phon = entry.get("phonetic", "")
    meanings = []
    for m in entry.get("meanings", [])[:3]:
        defs = [d.get("definition", "") for d in m.get("definitions", [])[:2]]
        meanings.append(f"{m.get('partOfSpeech','')}: " + "; ".join(defs))
    return phon, "\n".join(meanings)

class Bus(QObject):
    selected = Signal(str, str)

class RegionSelector(QWidget):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.origin = None
        self.current = None
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setWindowState(Qt.WindowState.WindowFullScreen)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.show()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 95))
        if self.origin and self.current:
            r = QRect(self.origin, self.current).normalized()
            p.fillRect(r, QColor(80, 150, 255, 45))
            p.setPen(QPen(QColor(110, 180, 255), 2))
            p.drawRect(r)

    def mousePressEvent(self, e):
        self.origin = e.position().toPoint()
        self.current = self.origin
        self.update()

    def mouseMoveEvent(self, e):
        if self.origin:
            self.current = e.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, e):
        if not self.origin:
            self.close()
            return
        self.current = e.position().toPoint()
        rect = QRect(self.origin, self.current).normalized()
        screen = self.screen()
        pix = screen.grabWindow(0, rect.x(), rect.y(), rect.width(), rect.height())
        self.close()
        if not pix.isNull():
            image = pix.toImage().convertToFormat(QImage.Format.Format_RGB888)
            ptr = image.bits()
            raw = bytes(ptr)
            pil = Image.frombytes("RGB", (image.width(), image.height()), raw, "raw", "RGB", image.bytesPerLine())
            try:
                text = pytesseract.image_to_string(pil, lang="eng")
            except Exception as ex:
                text = ""
                QMessageBox.warning(None, "OCR", f"Не удалось распознать текст: {ex}")
            if text.strip():
                self.callback(text.strip())
            else:
                QMessageBox.information(None, "LingoOverlay", "Текст не найден. Попробуй выделить область крупнее.")

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LingoOverlay")
        self.resize(620, 560)
        self.setStyleSheet("""
            QMainWindow, QWidget { background:#111318; color:#edf0f6; font-family:Segoe UI; font-size:10pt; }
            QTextEdit { background:#1b1f27; border:1px solid #303744; border-radius:10px; padding:10px; }
            QPushButton, QComboBox { background:#252c38; border:1px solid #394456; border-radius:8px; padding:8px 12px; }
            QPushButton:hover { background:#344258; }
            QLabel#muted { color:#9ba7b8; }
        """)
        central = QWidget()
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        title = QLabel("LingoOverlay")
        title.setFont(QFont("Segoe UI", 20, QFont.Weight.DemiBold))
        lay.addWidget(title)
        lay.addWidget(QLabel("Mouse 5 — выделить текст на экране"))
        row = QHBoxLayout()
        self.target = QComboBox()
        self.target.addItem("Русский", "ru")
        self.target.addItem("English", "en")
        self.target.addItem("Deutsch", "de")
        row.addWidget(QLabel("Перевод на:"))
        row.addWidget(self.target)
        self.pick = QPushButton("Выделить область")
        self.pick.clicked.connect(self.start_select)
        row.addWidget(self.pick)
        lay.addLayout(row)
        lay.addWidget(QLabel("Распознанный текст"))
        self.source = QTextEdit()
        self.source.setMaximumHeight(115)
        lay.addWidget(self.source)
        self.translate_btn = QPushButton("Перевести")
        self.translate_btn.clicked.connect(self.do_translate)
        lay.addWidget(self.translate_btn)
        lay.addWidget(QLabel("Перевод и словарная информация"))
        self.result = QTextEdit()
        self.result.setReadOnly(True)
        lay.addWidget(self.result)
        self.status = QLabel("Готово. Mouse 5 вызывает выделение области.")
        self.status.setObjectName("muted")
        lay.addWidget(self.status)
        self.bus = Bus()
        self.bus.selected.connect(self.on_selected)
        self.listener = mouse.Listener(on_click=self.on_mouse_click)
        self.listener.daemon = True
        self.listener.start()
        self.hotkey_down = False
        self.tray = QSystemTrayIcon(self)
        self.tray.setToolTip("LingoOverlay — Mouse 5")
        menu = QMenu()
        menu.addAction("Открыть", self.showNormal)
        menu.addAction("Выход", QApplication.quit)
        self.tray.setContextMenu(menu)
        self.tray.show()
        self.install_autostart()

    def install_autostart(self):
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
            exe = sys.executable if getattr(sys, "frozen", False) else ""
            if exe:
                winreg.SetValueEx(key, "LingoOverlay", 0, winreg.REG_SZ, f'"{exe}"')
            winreg.CloseKey(key)
        except Exception:
            pass

    def on_mouse_click(self, x, y, button, pressed):
        if button == mouse.Button.x2 and pressed and not self.hotkey_down:
            self.hotkey_down = True
            self.bus.selected.emit("", "hotkey")
        elif button == mouse.Button.x2 and not pressed:
            self.hotkey_down = False

    def on_selected(self, text, mode):
        if mode == "hotkey":
            self.start_select()
        else:
            self.source.setPlainText(text)
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def start_select(self):
        self.hide()
        QApplication.processEvents()
        self.selector = RegionSelector(self.on_ocr_done)

    def on_ocr_done(self, text):
        self.source.setPlainText(text)
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.do_translate()

    def do_translate(self):
        text = self.source.toPlainText().strip()
        if not text:
            return
        self.translate_btn.setEnabled(False)
        self.status.setText("Выполняется перевод…")
        target = self.target.currentData()
        def work():
            try:
                tr = translate(text, target)
                word_info = ""
                if target == "ru":
                    words = re.findall(r"[A-Za-z']{3,}", text)
                    if words:
                        try:
                            phon, definition = lookup(words[0])
                            word_info = f"\n\nПервое найденное слово: {words[0]}\nПроизношение: {phon}\n{definition}"
                        except Exception:
                            pass
                result = tr + word_info
            except Exception as ex:
                result = f"Не удалось получить перевод.\nПроверь подключение к интернету.\n\nПодробности: {ex}"
            self.bus.selected.emit(result, "result")
        threading.Thread(target=work, daemon=True).start()

    def closeEvent(self, event):
        event.ignore()
        self.hide()
        self.tray.showMessage("LingoOverlay", "Приложение продолжает работать в области уведомлений.")

    def on_result(self, text):
        self.result.setPlainText(text)
        self.status.setText("Перевод готов.")
        self.translate_btn.setEnabled(True)

def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    win = MainWindow()
    original = win.bus.selected
    def route(text, mode):
        if mode == "result":
            win.on_result(text)
        else:
            win.on_selected(text, mode)
    win.bus.selected.disconnect()
    win.bus.selected.connect(route)
    win.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
