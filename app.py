import os
import sys
import re
import json
import sqlite3
import urllib.parse
import urllib.request
import threading
import traceback
from pathlib import Path
from dataclasses import dataclass

from PySide6.QtCore import Qt, QRect, Signal, QObject, QTimer, QLockFile
from PySide6.QtGui import QColor, QPainter, QPen, QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QPushButton, QVBoxLayout,
    QHBoxLayout, QFrame, QLineEdit, QComboBox, QListWidget, QListWidgetItem,
    QStackedWidget, QMessageBox, QCheckBox, QFormLayout, QSystemTrayIcon,
    QMenu
)
from pynput import mouse
import pytesseract
from pytesseract import Output
from PIL import Image

APP_NAME = "LingoOverlay"
APP_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / APP_NAME
APP_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = APP_DIR / "lingo.db"
CONFIG_PATH = APP_DIR / "settings.json"
LOG_PATH = APP_DIR / "app.log"

DEFAULTS = {
    "target": "ru",
    "ai_key": "",
    "ai_model": "gpt-4o-mini",
    "auto_start": False,
    "ocr_lang": "eng",
}


def log_error(message):
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"\n[{__import__('datetime').datetime.now().isoformat()}]\n{message}\n")
    except Exception:
        pass


# Resolve Tesseract bundled into the PyInstaller one-file executable.
if getattr(sys, "frozen", False):
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    tess_dir = bundle_root / "Tesseract-OCR"
    tess_exe = tess_dir / "tesseract.exe"
    if tess_exe.exists():
        pytesseract.pytesseract.tesseract_cmd = str(tess_exe)
        tessdata = tess_dir / "tessdata"
        if tessdata.exists():
            os.environ["TESSDATA_PREFIX"] = str(tessdata)


def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return {**DEFAULTS, **data}
    except Exception:
        return DEFAULTS.copy()


def save_config(cfg):
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def connect_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS entries (
        id INTEGER PRIMARY KEY, word TEXT, context TEXT, translation TEXT,
        explanation TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS favorites (
        id INTEGER PRIMARY KEY, word TEXT UNIQUE, context TEXT,
        translation TEXT, explanation TEXT)"""
    )
    conn.commit()
    return conn


def call_ai(word, context, target, cfg):
    key = cfg.get("ai_key", "").strip()
    if not key:
        return None

    prompt = (
        "You are a precise bilingual dictionary and contextual translator. "
        f"Target language: {target}. Selected English word: {word!r}. "
        f"Sentence context: {context!r}. Return valid JSON with keys: "
        "translation, sentence_translation, part_of_speech, explanation, "
        "other_meanings (array), examples (array). "
        "Choose the meaning that fits the supplied context. If the context "
        "is insufficient, say so. Do not invent missing context."
    )
    body = {
        "model": cfg.get("ai_model", "gpt-4o-mini"),
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Return only valid JSON."},
            {"role": "user", "content": prompt},
        ],
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        payload = json.loads(response.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    return json.loads(content)


def fallback_translate(text, target):
    query = urllib.parse.urlencode(
        {"q": text[:4500], "langpair": "en|" + target}
    )
    request = urllib.request.Request(
        "https://api.mymemory.translated.net/get?" + query,
        headers={"User-Agent": "LingoOverlay/2.1"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload.get("responseData", {}).get(
        "translatedText", "Перевод не найден."
    )


class Bus(QObject):
    status = Signal(str)
    result = Signal(object)
    hotkey = Signal()


@dataclass
class WordBox:
    text: str
    rect: QRect
    line_key: tuple


class WordOverlay(QWidget):
    def __init__(self, screen_geometry, boxes, callback, close_callback):
        super().__init__(None)
        self.boxes = boxes
        self.callback = callback
        self.close_callback = close_callback
        self._closing = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        self.setGeometry(screen_geometry)
        self.setMouseTracking(True)
        self.hover = -1
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.hover >= 0:
            rect = self.boxes[self.hover].rect.adjusted(-2, -2, 2, 2)
            painter.setPen(QPen(QColor("#9A8CFF"), 1.5))
            painter.setBrush(QColor(124, 108, 255, 65))
            painter.drawRoundedRect(rect, 4, 4)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#171A25"))
        painter.drawRoundedRect(QRect(18, 18, 300, 44), 12, 12)
        painter.setPen(QColor("#F4F2FF"))
        painter.setFont(QFont("Segoe UI", 10, QFont.Weight.DemiBold))
        painter.drawText(
            QRect(32, 18, 280, 44),
            Qt.AlignmentFlag.AlignVCenter,
            "Нажми на слово  ·  Esc — закрыть",
        )

    def _word_at(self, pos):
        for index, box in enumerate(self.boxes):
            if box.rect.contains(pos):
                return index
        return -1

    def mouseMoveEvent(self, event):
        found = self._word_at(event.position().toPoint())
        if found != self.hover:
            self.hover = found
            self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.close()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        index = self._word_at(event.position().toPoint())
        if index < 0:
            return
        chosen = self.boxes[index]
        context = self.context_for(chosen)
        # Close first; callback is deferred to avoid overlapping top-level windows.
        self.close()
        QTimer.singleShot(80, lambda w=chosen.text, c=context: self.callback(w, c))

    def context_for(self, chosen):
        same_line = [
            box for box in self.boxes if box.line_key == chosen.line_key
        ]
        same_line.sort(key=lambda item: item.rect.x())
        return " ".join(box.text for box in same_line)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        if not self._closing:
            self._closing = True
            self.close_callback()
        super().closeEvent(event)


class Popup(QFrame):
    data_ready = Signal(object)

    def __init__(self, parent, word, context, target, cfg, on_saved):
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.word = word
        self.context = context
        self.cfg = cfg.copy()
        self.on_saved = on_saved
        self.data = {}
        self.data_ready.connect(self.render_data)
        self.setObjectName("wordPopup")
        self.setFixedWidth(410)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(9)

        top = QHBoxLayout()
        self.title = QLabel(word)
        self.title.setObjectName("popupTitle")
        top.addWidget(self.title)
        top.addStretch()
        close_button = QPushButton("×")
        close_button.setObjectName("iconButton")
        close_button.clicked.connect(self.close)
        top.addWidget(close_button)
        layout.addLayout(top)

        self.context_label = QLabel(context)
        self.context_label.setObjectName("muted")
        self.context_label.setWordWrap(True)
        layout.addWidget(self.context_label)

        self.body = QLabel("Анализирую контекст…")
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.body)

        self.sentence = QLabel("")
        self.sentence.setObjectName("sentence")
        self.sentence.setWordWrap(True)
        layout.addWidget(self.sentence)

        bottom = QHBoxLayout()
        favorite = QPushButton("☆  В избранное")
        favorite.clicked.connect(self.save)
        bottom.addWidget(favorite)
        copy_button = QPushButton("Копировать")
        copy_button.clicked.connect(
            lambda: QApplication.clipboard().setText(self.word)
        )
        bottom.addWidget(copy_button)
        layout.addLayout(bottom)
        self.favorite_button = favorite

        self.worker = threading.Thread(
            target=self.fetch, args=(target,), daemon=True
        )
        self.worker.start()

    def fetch(self, target):
        try:
            data = call_ai(self.word, self.context, target, self.cfg)
            if data is None:
                translation = fallback_translate(self.word, target)
                sentence = (
                    fallback_translate(self.context, target)
                    if self.context
                    else ""
                )
                data = {
                    "translation": translation,
                    "sentence_translation": sentence,
                    "part_of_speech": "",
                    "explanation": (
                        "Для контекстного AI-объяснения добавь API-ключ "
                        "в настройках. Сейчас показан обычный перевод."
                    ),
                    "other_meanings": [],
                    "examples": [],
                }
        except Exception as exc:
            log_error(traceback.format_exc())
            data = {
                "translation": "Не удалось получить перевод",
                "sentence_translation": "",
                "part_of_speech": "",
                "explanation": f"Проверь интернет и настройки API.\n{exc}",
                "other_meanings": [],
                "examples": [],
            }
        self.data_ready.emit(data)

    def render_data(self, data):
        self.data = data
        lines = [f"<b>{data.get('translation', '')}</b>"]
        if data.get("part_of_speech"):
            lines.append(
                f"<span style='color:#9DA6BB'>"
                f"{data['part_of_speech']}</span>"
            )
        if data.get("explanation"):
            lines.append(data["explanation"])
        if data.get("other_meanings"):
            lines.append(
                "<br><b>Другие значения</b><br>"
                + "<br>".join("• " + str(x) for x in data["other_meanings"])
            )
        if data.get("examples"):
            lines.append(
                "<br><b>Примеры</b><br>"
                + "<br>".join("• " + str(x) for x in data["examples"])
            )
        self.body.setText("<br>".join(lines))
        sentence = data.get("sentence_translation", "")
        self.sentence.setText(
            "Перевод предложения: " + sentence if sentence else ""
        )

    def save(self):
        data = getattr(self, "data", {})
        conn = connect_db()
        conn.execute(
            """INSERT OR REPLACE INTO favorites
            (word, context, translation, explanation) VALUES (?, ?, ?, ?)""",
            (
                self.word,
                self.context,
                data.get("translation", ""),
                data.get("explanation", ""),
            ),
        )
        conn.commit()
        conn.close()
        self.favorite_button.setText("✓  Сохранено")
        self.on_saved()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.overlay = None
        self.popup = None
        self.listener = None
        self.hotkey_down = False
        self.mode_active = False
        self.capture_busy = False
        self.last_hotkey_at = 0.0

        self.setWindowTitle("LingoOverlay")
        self.resize(1120, 760)
        self.setMinimumSize(940, 640)
        self.bus = Bus()
        self.bus.status.connect(self.set_status)
        self.bus.hotkey.connect(self.activate_word_mode)
        self.bus.result.connect(self.dict_result.setText) if hasattr(
            self, "dict_result"
        ) else None

        self.setStyleSheet(STYLE)
        root = QWidget()
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(226)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(18, 24, 18, 18)
        side_layout.setSpacing(8)

        brand = QLabel('lingo<span style="color:#9B8CFF">.</span>')
        brand.setObjectName("brand")
        side_layout.addWidget(brand)
        subtitle = QLabel("SCREEN LANGUAGE ASSISTANT")
        subtitle.setObjectName("eyebrow")
        side_layout.addWidget(subtitle)
        side_layout.addSpacing(24)

        self.nav = []
        self.stack = QStackedWidget()
        nav_items = [
            ("Переводчик", "⌕"),
            ("Словарь", "Aa"),
            ("История", "◷"),
            ("Избранное", "☆"),
            ("Настройки", "⚙"),
        ]
        for title, symbol in nav_items:
            button = QPushButton(f"{symbol}     {title}")
            button.setObjectName("navButton")
            button.setCheckable(True)
            button.clicked.connect(
                lambda checked=False, i=len(self.nav): self.navigate(i)
            )
            side_layout.addWidget(button)
            self.nav.append(button)

        side_layout.addStretch()
        hint = QLabel("MOUSE 5\nНажми, чтобы выбрать слово прямо на экране")
        hint.setObjectName("sideHint")
        hint.setWordWrap(True)
        side_layout.addWidget(hint)
        version = QLabel("LINGOOVERLAY  ·  BETA")
        version.setObjectName("eyebrow")
        side_layout.addWidget(version)

        outer.addWidget(sidebar)
        outer.addWidget(self.stack, 1)

        self.pages = [
            self.make_translator(),
            self.make_dictionary(),
            self.make_history(),
            self.make_favorites(),
            self.make_settings(),
        ]
        for page in self.pages:
            self.stack.addWidget(page)

        self.bus.result.connect(self.dict_result.setText)
        self.navigate(0)
        self.create_tray()
        self.start_listener()
        self.sync_autostart()

    def page_shell(self, kicker, title, description):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(38, 32, 38, 30)
        layout.setSpacing(18)
        label = QLabel(kicker.upper())
        label.setObjectName("eyebrow")
        layout.addWidget(label)
        heading = QLabel(title)
        heading.setObjectName("pageTitle")
        layout.addWidget(heading)
        desc = QLabel(description)
        desc.setObjectName("muted")
        desc.setWordWrap(True)
        layout.addWidget(desc)
        return widget, layout

    def make_translator(self):
        widget, layout = self.page_shell(
            "WORKSPACE  /  01",
            "Переводчик",
            "Выбирай слово прямо на экране — LingoOverlay поймёт его окружение и покажет значение.",
        )
        hero = QFrame()
        hero.setObjectName("hero")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(24, 22, 24, 22)
        hero_layout.setSpacing(12)

        row = QHBoxLayout()
        label = QLabel("SCREEN PICKER")
        label.setObjectName("eyebrow")
        row.addWidget(label)
        row.addStretch()
        self.target = QComboBox()
        self.fill_targets(self.target)
        self.target.setCurrentIndex(
            max(0, self.target.findData(self.cfg["target"]))
        )
        self.target.currentIndexChanged.connect(self.change_target)
        row.addWidget(QLabel("Перевод на"))
        row.addWidget(self.target)
        hero_layout.addLayout(row)

        heading = QLabel("Найди значение слова\nне выходя из приложения")
        heading.setObjectName("heroTitle")
        hero_layout.addWidget(heading)
        text = QLabel(
            "Нажми Mouse 5, затем кликни по любому распознанному слову. "
            "Контекст предложения будет передан вместе со словом."
        )
        text.setObjectName("heroText")
        text.setWordWrap(True)
        hero_layout.addWidget(text)

        actions = QHBoxLayout()
        start = QPushButton("⌕   Выбрать слово на экране")
        start.setObjectName("primary")
        start.clicked.connect(self.activate_word_mode)
        actions.addWidget(start)
        actions.addStretch()
        hero_layout.addLayout(actions)
        layout.addWidget(hero)

        cards = QHBoxLayout()
        cards.setSpacing(14)
        for title, description in [
            ("Контекст", "Учитывает предложение вокруг слова"),
            ("Словарь", "Значения, часть речи и примеры"),
            ("История", "Недавние запросы сохраняются"),
        ]:
            card = QFrame()
            card.setObjectName("featureCard")
            card_layout = QVBoxLayout(card)
            title_label = QLabel(title)
            title_label.setObjectName("cardTitle")
            desc_label = QLabel(description)
            desc_label.setObjectName("muted")
            desc_label.setWordWrap(True)
            card_layout.addWidget(title_label)
            card_layout.addWidget(desc_label)
            cards.addWidget(card)
        layout.addLayout(cards)
        layout.addStretch()
        self.status_label = QLabel("Готово · Mouse 5 активен")
        self.status_label.setObjectName("statusLine")
        layout.addWidget(self.status_label)
        return widget

    def make_dictionary(self):
        widget, layout = self.page_shell(
            "REFERENCE  /  02",
            "Словарь",
            "Быстрый поиск слова вручную, если оно не находится на экране.",
        )
        card = QFrame()
        card.setObjectName("panel")
        card_layout = QVBoxLayout(card)
        self.dict_input = QLineEdit()
        self.dict_input.setPlaceholderText("Например, figure out")
        self.dict_input.returnPressed.connect(self.manual_lookup)
        card_layout.addWidget(self.dict_input)
        button = QPushButton("Найти значение")
        button.setObjectName("primary")
        button.clicked.connect(self.manual_lookup)
        card_layout.addWidget(button)
        self.dict_result = QLabel("Здесь появится перевод и объяснение.")
        self.dict_result.setWordWrap(True)
        self.dict_result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        card_layout.addWidget(self.dict_result)
        layout.addWidget(card)
        layout.addStretch()
        return widget

    def make_history(self):
        widget, layout = self.page_shell(
            "ACTIVITY  /  03",
            "История",
            "Слова и контекст, которые ты недавно открывала.",
        )
        self.history_list = QListWidget()
        self.history_list.itemDoubleClicked.connect(self.open_history_item)
        layout.addWidget(self.history_list)
        button = QPushButton("Обновить историю")
        button.clicked.connect(self.refresh_history)
        layout.addWidget(button)
        return widget

    def make_favorites(self):
        widget, layout = self.page_shell(
            "YOUR WORDS  /  04",
            "Избранное",
            "Сохраняй полезные слова и возвращайся к ним позже.",
        )
        self.fav_list = QListWidget()
        self.fav_list.itemDoubleClicked.connect(self.open_favorite_item)
        layout.addWidget(self.fav_list)
        button = QPushButton("Обновить избранное")
        button.clicked.connect(self.refresh_favorites)
        layout.addWidget(button)
        return widget

    def make_settings(self):
        widget, layout = self.page_shell(
            "PREFERENCES  /  05",
            "Настройки",
            "Настрой контекстный AI-перевод и поведение приложения.",
        )
        card = QFrame()
        card.setObjectName("panel")
        form = QFormLayout(card)
        form.setSpacing(14)

        self.key_input = QLineEdit(self.cfg.get("ai_key", ""))
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("Вставь свой API-ключ")
        form.addRow("OpenAI API key", self.key_input)

        self.model_input = QLineEdit(
            self.cfg.get("ai_model", "gpt-4o-mini")
        )
        form.addRow("Модель", self.model_input)

        self.auto_check = QCheckBox(
            "Запускать LingoOverlay вместе с Windows"
        )
        self.auto_check.setChecked(self.cfg.get("auto_start", False))
        form.addRow("Автозапуск", self.auto_check)

        note = QLabel(
            "AI-контекст требует собственного API-ключа OpenAI. "
            "Запросы к API могут быть платными. Без ключа используется "
            "обычный онлайн-перевод без полноценного анализа контекста. "
            "Ключ хранится локально в настройках Windows-профиля."
        )
        note.setObjectName("muted")
        note.setWordWrap(True)
        form.addRow("", note)

        save_button = QPushButton("Сохранить настройки")
        save_button.setObjectName("primary")
        save_button.clicked.connect(self.save_settings)
        form.addRow("", save_button)
        layout.addWidget(card)
        layout.addStretch()
        return widget

    def fill_targets(self, combo):
        for label, code in [
            ("Русский", "ru"),
            ("English", "en"),
            ("Deutsch", "de"),
            ("Español", "es"),
            ("Français", "fr"),
            ("Italiano", "it"),
            ("Türkçe", "tr"),
        ]:
            combo.addItem(label, code)

    def navigate(self, index):
        self.stack.setCurrentIndex(index)
        for i, button in enumerate(self.nav):
            button.setChecked(i == index)
        if index == 2:
            self.refresh_history()
        elif index == 3:
            self.refresh_favorites()

    def set_status(self, message):
        if hasattr(self, "status_label"):
            self.status_label.setText(message)

    def change_target(self):
        self.cfg["target"] = self.target.currentData()
        save_config(self.cfg)

    def start_listener(self):
        if self.listener is not None:
            return
        self.listener = mouse.Listener(on_click=self.mouse_click)
        self.listener.daemon = True
        self.listener.start()

    def mouse_click(self, x, y, button, pressed):
        if button != mouse.Button.x2:
            return
        if pressed and not self.hotkey_down:
            self.hotkey_down = True
            self.bus.hotkey.emit()
        elif not pressed:
            self.hotkey_down = False

    def activate_word_mode(self):
        # Guard against repeated Mouse 5 events and re-entrant activation.
        if self.mode_active or self.capture_busy:
            return
        self.mode_active = True
        self.capture_busy = True
        if self.overlay is not None:
            self.overlay.close()
            self.overlay = None

        self.hide()
        QApplication.processEvents()

        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.capture_busy = False
            self.mode_active = False
            self.showNormal()
            self.set_status("Не найден экран для захвата")
            return

        try:
            pixmap = screen.grabWindow(0)
            if pixmap.isNull():
                raise RuntimeError("Windows не вернула снимок экрана.")

            image = pixmap.toImage().convertToFormat(
                # QImage.Format_RGB32
                4
            )
            bytes_per_line = image.bytesPerLine()
            raw = bytes(image.bits())
            pil_image = Image.frombytes(
                "RGB",
                (image.width(), image.height()),
                raw,
                "raw",
                "BGRX",
                bytes_per_line,
            )

            self.set_status("Распознаю текст на экране…")
            QApplication.processEvents()

            ocr_data = pytesseract.image_to_data(
                pil_image,
                lang=self.cfg.get("ocr_lang", "eng"),
                output_type=Output.DICT,
                config="--psm 11",
            )

            boxes = []
            geometry = screen.geometry()
            for index, raw_text in enumerate(ocr_data["text"]):
                word = raw_text.strip()
                if not word or not re.search(r"[A-Za-z]", word):
                    continue
                try:
                    confidence = float(ocr_data["conf"][index])
                except (TypeError, ValueError):
                    confidence = 0
                if confidence < 25:
                    continue

                left, top, width, height = map(
                    int,
                    (
                        ocr_data["left"][index],
                        ocr_data["top"][index],
                        ocr_data["width"][index],
                        ocr_data["height"][index],
                    ),
                )
                line_key = (
                    ocr_data["block_num"][index],
                    ocr_data["par_num"][index],
                    ocr_data["line_num"][index],
                )
                boxes.append(
                    WordBox(
                        word,
                        QRect(
                            left,
                            top,
                            max(1, width),
                            max(1, height),
                        ),
                        line_key,
                    )
                )

            if not boxes:
                raise RuntimeError(
                    "Не удалось распознать слова. Попробуй увеличить "
                    "масштаб текста или открыть экран с более чётким текстом."
                )

            self.capture_busy = False
            self.mode_active = True
            self.overlay = WordOverlay(
                geometry, boxes, self.open_word, self.overlay_finished
            )
            self.set_status(
                f"Найдено слов: {len(boxes)} · нажми на слово или Esc"
            )

        except Exception as exc:
            log_error(traceback.format_exc())
            self.capture_busy = False
            self.mode_active = False
            self.overlay = None
            self.showNormal()
            self.raise_()
            self.activateWindow()
            QMessageBox.warning(
                self,
                "LingoOverlay — распознавание",
                f"Не удалось подготовить экранный словарь.\n\n{exc}\n\n"
                f"Подробности сохранены в:\n{LOG_PATH}",
            )
            self.set_status("Не удалось распознать экран")

    def overlay_finished(self):
        self.overlay = None
        self.mode_active = False
        if not self.isVisible():
            self.showNormal()
            self.raise_()

    def open_word(self, word, context):
        self.mode_active = False
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.set_status(f"Выбрано: {word}")
        if self.popup is not None:
            self.popup.close()
            self.popup.deleteLater()
            self.popup = None

        self.popup = Popup(
            self,
            word,
            context,
            self.cfg["target"],
            self.cfg,
            self.refresh_favorites,
        )
        self.popup.adjustSize()
        center = self.frameGeometry().center()
        self.popup.move(center - self.popup.rect().center())
        self.popup.show()
        self.save_history(word, context)

    def save_history(self, word, context):
        conn = connect_db()
        conn.execute(
            "INSERT INTO entries(word, context) VALUES (?, ?)",
            (word, context),
        )
        conn.commit()
        conn.close()

    def refresh_history(self):
        self.history_list.clear()
        conn = connect_db()
        rows = conn.execute(
            "SELECT word, context, created FROM entries "
            "ORDER BY id DESC LIMIT 200"
        ).fetchall()
        conn.close()
        for word, context, created in rows:
            item = QListWidgetItem(f"{word}   ·   {context}")
            item.setData(Qt.ItemDataRole.UserRole, (word, context))
            self.history_list.addItem(item)

    def refresh_favorites(self):
        if not hasattr(self, "fav_list"):
            return
        self.fav_list.clear()
        conn = connect_db()
        rows = conn.execute(
            "SELECT word, context, translation FROM favorites ORDER BY word"
        ).fetchall()
        conn.close()
        for word, context, translation in rows:
            item = QListWidgetItem(f"{word}   ·   {translation}")
            item.setData(Qt.ItemDataRole.UserRole, (word, context))
            self.fav_list.addItem(item)

    def open_history_item(self, item):
        word, context = item.data(Qt.ItemDataRole.UserRole)
        self.open_word(word, context)

    def open_favorite_item(self, item):
        word, context = item.data(Qt.ItemDataRole.UserRole)
        self.open_word(word, context)

    def manual_lookup(self):
        word = self.dict_input.text().strip()
        if not word:
            return
        self.dict_result.setText("Ищу перевод…")
        target = self.cfg["target"]
        cfg = self.cfg.copy()

        def work():
            try:
                data = call_ai(word, word, target, cfg)
                if data is None:
                    data = {
                        "translation": fallback_translate(word, target),
                        "explanation": (
                            "Для AI-объяснения добавь API-ключ в настройках."
                        ),
                    }
                result = (
                    f"{data.get('translation', '')}\n\n"
                    f"{data.get('part_of_speech', '')}\n"
                    f"{data.get('explanation', '')}"
                )
            except Exception as exc:
                log_error(traceback.format_exc())
                result = f"Ошибка перевода: {exc}"
            self.bus.result.emit(result)

        threading.Thread(target=work, daemon=True).start()

    def save_settings(self):
        self.cfg["ai_key"] = self.key_input.text().strip()
        self.cfg["ai_model"] = (
            self.model_input.text().strip() or "gpt-4o-mini"
        )
        self.cfg["auto_start"] = self.auto_check.isChecked()
        save_config(self.cfg)
        self.sync_autostart()
        QMessageBox.information(self, "Настройки", "Настройки сохранены.")

    def sync_autostart(self):
        if sys.platform != "win32":
            return
        try:
            import winreg

            registry_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                registry_path,
                0,
                winreg.KEY_SET_VALUE,
            )
            if self.cfg.get("auto_start") and getattr(sys, "frozen", False):
                winreg.SetValueEx(
                    key,
                    APP_NAME,
                    0,
                    winreg.REG_SZ,
                    f'"{sys.executable}"',
                )
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
        except Exception:
            log_error(traceback.format_exc())

    def create_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setToolTip("LingoOverlay · Mouse 5")
        menu = QMenu()
        menu.addAction("Открыть", self.showNormal)
        menu.addAction("Выбрать слово", self.activate_word_mode)
        menu.addSeparator()
        menu.addAction("Выход", self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.show()

    def quit_app(self):
        if self.listener is not None:
            try:
                self.listener.stop()
            except Exception:
                pass
        QApplication.quit()

    def closeEvent(self, event):
        event.ignore()
        self.hide()
        if hasattr(self, "tray") and self.tray.isVisible():
            self.tray.showMessage(
                "LingoOverlay",
                "Приложение продолжает работать в системном трее.",
                QSystemTrayIcon.MessageIcon.Information,
                1800,
            )


STYLE = """
QMainWindow,QWidget{background:#10121A;color:#F0F1F8;font-family:"Segoe UI";font-size:10pt}
#sidebar{background:#151823;border-right:1px solid #252A3A}
#brand{font-size:29pt;font-weight:750;color:#F7F6FF}
#eyebrow{color:#858DA5;font-size:8pt;font-weight:700;letter-spacing:1.5px}
#navButton{background:transparent;border:0;border-radius:10px;text-align:left;padding:13px 14px;color:#AEB4C6;font-weight:600}
#navButton:hover{background:#202438;color:#F5F4FF}
#navButton:checked{background:#292641;color:#C5BBFF;border-left:3px solid #9B8CFF}
#sideHint{background:#202335;border:1px solid #30334B;border-radius:12px;padding:13px;color:#C5C9D8;font-size:9pt}
#pageTitle{font-size:27pt;font-weight:700;color:#F7F7FC}
#muted{color:#9BA3B8}
#hero{background:#1A1D2B;border:1px solid #34324C;border-radius:18px}
#heroTitle{font-size:23pt;font-weight:700;color:#F5F2FF}
#heroText{font-size:11pt;color:#ADB3C8;max-width:650px}
#featureCard,#panel{background:#171B27;border:1px solid #2A3040;border-radius:14px;padding:16px}
#cardTitle{font-size:12pt;font-weight:650;color:#E8E8F2}
#statusLine{color:#929BB0;padding:8px 0}
QPushButton{background:#252A3A;border:1px solid #3A4055;border-radius:9px;padding:10px 14px;color:#E8EAF4;font-weight:600}
QPushButton:hover{background:#30364A;border-color:#565D78}
QPushButton:pressed{background:#222638}
QPushButton#primary{background:#7567D9;border:1px solid #887BEA;color:white;padding:12px 18px}
QPushButton#primary:hover{background:#8577EA}
QPushButton#iconButton{padding:3px 9px;font-size:16pt;background:transparent;border:0}
QLineEdit,QComboBox,QTextEdit,QListWidget{background:#111520;border:1px solid #30384B;border-radius:9px;padding:11px;color:#F0F1F8;selection-background-color:#6256B8}
QComboBox::drop-down{border:0;width:24px}
QComboBox QAbstractItemView{background:#1B2030;color:#F1F1F8;selection-background-color:#6256B8}
QListWidget::item{padding:13px;border-bottom:1px solid #292F3F}
QCheckBox{spacing:10px;color:#E2E4EF}
QLabel#popupTitle{font-size:20pt;font-weight:700;color:#F7F5FF}
QFrame#wordPopup{background:#1A1E2B;border:1px solid #514A79;border-radius:15px}
QLabel#sentence{background:#24283A;border-radius:9px;padding:10px;color:#C9CDE0}
"""


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    # A machine-wide-per-user lock prevents multiple GUI instances.
    lock = QLockFile(str(APP_DIR / "LingoOverlay.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        # Existing instance already owns the lock; do not start another copy.
        return 0

    try:
        window = MainWindow()
        window.show()
        return app.exec()
    except Exception:
        log_error(traceback.format_exc())
        try:
            QMessageBox.critical(
                None,
                "LingoOverlay — ошибка запуска",
                f"Приложение столкнулось с ошибкой.\n\nЛог:\n{LOG_PATH}",
            )
        except Exception:
            pass
        return 1
    finally:
        lock.unlock()


if __name__ == "__main__":
    sys.exit(main())
