import os, sys, re, json, sqlite3, urllib.parse, urllib.request, threading, traceback
from pathlib import Path
from dataclasses import dataclass

from PySide6.QtCore import Qt, QRect, QRectF, QPoint, Signal, QObject, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QFont, QGuiApplication, QPixmap, QAction
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QLabel, QPushButton,
    QVBoxLayout, QHBoxLayout, QGridLayout, QFrame, QTextEdit, QLineEdit, QComboBox,
    QListWidget, QListWidgetItem, QStackedWidget, QMessageBox, QCheckBox, QFormLayout,
    QSystemTrayIcon, QMenu, QDialog, QScrollArea, QSizePolicy)
from pynput import mouse
import pytesseract
from pytesseract import Output
from PIL import Image

APP_NAME = 'LingoOverlay'
APP_DIR = Path(os.getenv('APPDATA', str(Path.home()))) / APP_NAME
APP_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = APP_DIR / 'lingo.db'
CONFIG_PATH = APP_DIR / 'settings.json'

# Resolve the bundled Tesseract installation in a PyInstaller one-file build.
if getattr(sys, 'frozen', False):
    root = Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent))
    tess = root / 'Tesseract-OCR' / 'tesseract.exe'
    if tess.exists():
        pytesseract.pytesseract.tesseract_cmd = str(tess)
        os.environ['TESSDATA_PREFIX'] = str(root / 'Tesseract-OCR' / 'tessdata')

DEFAULTS = {'target':'ru', 'ai_key':'', 'ai_model':'gpt-4o-mini', 'auto_start':False, 'ocr_lang':'eng'}

def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        return {**DEFAULTS, **data}
    except Exception:
        return DEFAULTS.copy()

def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')

def connect_db():
    c = sqlite3.connect(DB_PATH)
    c.execute('CREATE TABLE IF NOT EXISTS entries (id INTEGER PRIMARY KEY, word TEXT, context TEXT, translation TEXT, explanation TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP)')
    c.execute('CREATE TABLE IF NOT EXISTS favorites (id INTEGER PRIMARY KEY, word TEXT UNIQUE, context TEXT, translation TEXT, explanation TEXT)')
    c.commit(); return c

def call_ai(word, context, target, cfg):
    key = cfg.get('ai_key','').strip()
    if not key:
        return None
    prompt = ('You are a precise bilingual dictionary and contextual translator. '
              f'Target language: {target}. Selected English word: {word!r}. '
              f'Full screen context: {context!r}. Return concise valid JSON with keys '
              'translation (best meaning of the selected word in this context), '
              'sentence_translation (translation of the full sentence), part_of_speech, '
              'explanation (simple explanation in target language), other_meanings (array of up to 3), '
              'examples (array of up to 2 short English examples with translations). '
              'If context is ambiguous, say so briefly. Do not invent a sentence.')
    body = {'model': cfg.get('ai_model','gpt-4o-mini'), 'temperature':0.2,
            'messages':[{'role':'system','content':'Return only valid JSON.'},{'role':'user','content':prompt}]}
    req = urllib.request.Request('https://api.openai.com/v1/chat/completions',
        data=json.dumps(body).encode(), headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=35) as r: data=json.loads(r.read().decode())
    content=data['choices'][0]['message']['content']
    content=re.sub(r'^```(?:json)?\s*|\s*```$', '', content.strip(), flags=re.I)
    return json.loads(content)

def fallback_translate(text, target):
    pair = 'en|' + target
    q=urllib.parse.urlencode({'q':text[:4500], 'langpair':pair})
    req=urllib.request.Request('https://api.mymemory.translated.net/get?'+q, headers={'User-Agent':'LingoOverlay/2.0'})
    with urllib.request.urlopen(req, timeout=15) as r: data=json.loads(r.read().decode())
    return data.get('responseData',{}).get('translatedText','Перевод не найден.')

class Bus(QObject):
    status=Signal(str); result=Signal(object); overlay_closed=Signal(); hotkey=Signal()

@dataclass
class WordBox:
    text: str
    rect: QRect
    line_key: tuple

class WordOverlay(QWidget):
    def __init__(self, pixmap, boxes, callback, close_callback):
        super().__init__()
        self.pixmap=pixmap; self.boxes=boxes; self.callback=callback; self.close_callback=close_callback
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setGeometry(QGuiApplication.primaryScreen().geometry())
        self.setMouseTracking(True); self.hover=-1
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.show(); self.raise_(); self.activateWindow()

    def paintEvent(self, _):
        p=QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # The captured desktop is not painted: the real desktop remains visible beneath the transparent overlay.
        if self.hover>=0:
            r=self.boxes[self.hover].rect.adjusted(-2,-2,2,2)
            p.setPen(QPen(QColor('#9A8CFF'),1.5)); p.setBrush(QColor(124,108,255,65)); p.drawRoundedRect(r,4,4)
        # Small instruction chip
        p.setPen(Qt.PenStyle.NoPen); p.setBrush(QColor('#171A25')); p.drawRoundedRect(QRect(18,18,270,42),12,12)
        p.setPen(QColor('#F4F2FF')); p.setFont(QFont('Segoe UI',10,QFont.Weight.DemiBold)); p.drawText(QRect(32,18,250,42),Qt.AlignmentFlag.AlignVCenter,'Нажми на слово  ·  Esc — закрыть')

    def mouseMoveEvent(self,e):
        pos=e.position().toPoint(); found=-1
        for i,b in enumerate(self.boxes):
            if b.rect.contains(pos): found=i; break
        if found!=self.hover: self.hover=found; self.update()

    def mousePressEvent(self,e):
        if e.button()==Qt.MouseButton.RightButton:
            self.close(); return
        pos=e.position().toPoint()
        for b in self.boxes:
            if b.rect.contains(pos):
                context=self.context_for(b)
                self.close(); self.callback(b.text,context); return

    def context_for(self, chosen):
        same=[b for b in self.boxes if b.line_key==chosen.line_key]
        same.sort(key=lambda x:x.rect.x())
        return ' '.join(b.text for b in same)

    def keyPressEvent(self,e):
        if e.key()==Qt.Key.Key_Escape: self.close()
        else: super().keyPressEvent(e)
    def closeEvent(self,e):
        self.close_callback(); super().closeEvent(e)

class Popup(QFrame):
    data_ready=Signal(object)
    def __init__(self, parent, word, context, target, cfg, on_saved):
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.word=word; self.context=context; self.cfg=cfg; self.on_saved=on_saved
        self.data_ready.connect(self.render_data)
        self.setObjectName('wordPopup'); self.setFixedWidth(390)
        lay=QVBoxLayout(self); lay.setContentsMargins(18,16,18,16); lay.setSpacing(9)
        top=QHBoxLayout(); self.title=QLabel(word); self.title.setObjectName('popupTitle'); top.addWidget(self.title); top.addStretch()
        close=QPushButton('×'); close.setObjectName('iconButton'); close.clicked.connect(self.close); top.addWidget(close); lay.addLayout(top)
        self.context_label=QLabel(context); self.context_label.setObjectName('muted'); self.context_label.setWordWrap(True); lay.addWidget(self.context_label)
        self.body=QLabel('Анализирую контекст…'); self.body.setWordWrap(True); self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse); lay.addWidget(self.body)
        self.sentence=QLabel(''); self.sentence.setObjectName('sentence'); self.sentence.setWordWrap(True); lay.addWidget(self.sentence)
        bottom=QHBoxLayout(); self.favorite=QPushButton('☆  В избранное'); self.favorite.clicked.connect(self.save); bottom.addWidget(self.favorite); self.copy=QPushButton('Копировать'); self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self.word)); bottom.addWidget(self.copy); lay.addLayout(bottom)
        self.worker=threading.Thread(target=self.fetch,args=(target,),daemon=True); self.worker.start()

    def fetch(self,target):
        try:
            data=call_ai(self.word,self.context,target,self.cfg)
            if data is None:
                tr=fallback_translate(self.word,target)
                sentence=fallback_translate(self.context,target) if self.context else ''
                data={'translation':tr,'sentence_translation':sentence,'part_of_speech':'','explanation':'Для контекстного AI-объяснения добавь API-ключ в настройках. Сейчас показан обычный перевод.','other_meanings':[],'examples':[]}
        except Exception as ex:
            data={'translation':'Не удалось получить перевод','sentence_translation':'','part_of_speech':'','explanation':f'Проверь интернет и настройки API.\n{ex}','other_meanings':[],'examples':[]}
        self.data_ready.emit(data)

    def render_data(self,d):
        lines=[f"<b>{d.get('translation','')}</b>"]
        if d.get('part_of_speech'): lines.append(f"<span style='color:#9DA6BB'>{d['part_of_speech']}</span>")
        if d.get('explanation'): lines.append(d['explanation'])
        if d.get('other_meanings'): lines.append('<br><b>Другие значения</b><br>'+ '<br>'.join('• '+str(x) for x in d['other_meanings']))
        if d.get('examples'): lines.append('<br><b>Примеры</b><br>'+ '<br>'.join('• '+str(x) for x in d['examples']))
        self.body.setText('<br>'.join(lines)); self.sentence.setText(('Перевод предложения: '+d.get('sentence_translation','')) if d.get('sentence_translation') else '')
        self.data=d
    def save(self):
        d=getattr(self,'data',{})
        c=connect_db(); c.execute('INSERT OR REPLACE INTO favorites(word,context,translation,explanation) VALUES(?,?,?,?)',(self.word,self.context,d.get('translation',''),d.get('explanation',''))); c.commit(); c.close()
        self.favorite.setText('✓  Сохранено'); self.on_saved()

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__(); self.cfg=load_config(); self.overlay=None; self.popup=None; self.hotkey_down=False
        self.setWindowTitle('LingoOverlay'); self.resize(1120,760); self.setMinimumSize(940,640)
        self.bus=Bus(); self.bus.status.connect(self.set_status); self.bus.hotkey.connect(self.activate_word_mode)
        self.setStyleSheet(STYLE)
        root=QWidget(); self.setCentralWidget(root); outer=QHBoxLayout(root); outer.setContentsMargins(0,0,0,0); outer.setSpacing(0)
        side=QFrame(); side.setObjectName('sidebar'); side.setFixedWidth(226); sl=QVBoxLayout(side); sl.setContentsMargins(18,24,18,18); sl.setSpacing(8)
        brand=QLabel('lingo<span style="color:#9B8CFF">.</span>'); brand.setObjectName('brand'); sl.addWidget(brand)
        sub=QLabel('SCREEN LANGUAGE ASSISTANT'); sub.setObjectName('eyebrow'); sl.addWidget(sub); sl.addSpacing(24)
        self.nav=[]; self.stack=QStackedWidget()
        for title,icon in [('Переводчик','⌕'),('Словарь','Aa'),('История','◷'),('Избранное','☆'),('Настройки','⚙')]:
            b=QPushButton(f'{icon}     {title}'); b.setObjectName('navButton'); b.setCheckable(True); b.clicked.connect(lambda checked, i=len(self.nav): self.navigate(i)); sl.addWidget(b); self.nav.append(b)
        sl.addStretch(); hint=QLabel('MOUSE 5\nНажми, чтобы выбрать слово прямо на экране'); hint.setObjectName('sideHint'); hint.setWordWrap(True); sl.addWidget(hint)
        ver=QLabel('LINGOOVERLAY  ·  BETA'); ver.setObjectName('eyebrow'); sl.addWidget(ver)
        outer.addWidget(side); outer.addWidget(self.stack,1)
        self.pages=[self.make_translator(),self.make_dictionary(),self.make_history(),self.make_favorites(),self.make_settings()]
        # Connect this signal only after make_dictionary() has created dict_result.
        self.bus.result.connect(self.dict_result.setText)
        for p in self.pages: self.stack.addWidget(p)
        self.navigate(0); self.create_tray(); self.start_listener(); self.sync_autostart()

    def page_shell(self,kicker,title,desc):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(38,32,38,30); l.setSpacing(18)
        k=QLabel(kicker.upper()); k.setObjectName('eyebrow'); l.addWidget(k)
        t=QLabel(title); t.setObjectName('pageTitle'); l.addWidget(t)
        d=QLabel(desc); d.setObjectName('muted'); d.setWordWrap(True); l.addWidget(d)
        return w,l

    def make_translator(self):
        w,l=self.page_shell('WORKSPACE  /  01','Переводчик','Выбирай слово прямо на экране — LingoOverlay поймёт его окружение и покажет значение.')
        hero=QFrame(); hero.setObjectName('hero'); hl=QVBoxLayout(hero); hl.setContentsMargins(24,22,24,22); hl.setSpacing(12)
        row=QHBoxLayout(); label=QLabel('SCREEN PICKER'); label.setObjectName('eyebrow'); row.addWidget(label); row.addStretch(); self.target=QComboBox(); self.fill_targets(self.target); self.target.setCurrentIndex(max(0,self.target.findData(self.cfg['target']))); self.target.currentIndexChanged.connect(self.change_target); row.addWidget(QLabel('Перевод на')); row.addWidget(self.target); hl.addLayout(row)
        h=QLabel('Найди значение слова\nне выходя из приложения'); h.setObjectName('heroTitle'); hl.addWidget(h)
        p=QLabel('Нажми Mouse 5, затем кликни по любому распознанному слову. Контекст предложения будет передан вместе со словом.'); p.setObjectName('heroText'); p.setWordWrap(True); hl.addWidget(p)
        actions=QHBoxLayout(); start=QPushButton('⌕   Выбрать слово на экране'); start.setObjectName('primary'); start.clicked.connect(self.activate_word_mode); actions.addWidget(start); actions.addStretch(); hl.addLayout(actions); l.addWidget(hero)
        row=QHBoxLayout(); row.setSpacing(14)
        for title,desc in [('Контекст','Учитывает предложение вокруг слова'),('Словарь','Значения, часть речи и примеры'),('История','Недавние запросы сохраняются')]:
            c=QFrame(); c.setObjectName('featureCard'); cl=QVBoxLayout(c); a=QLabel(title); a.setObjectName('cardTitle'); b=QLabel(desc); b.setObjectName('muted'); b.setWordWrap(True); cl.addWidget(a); cl.addWidget(b); row.addWidget(c)
        l.addLayout(row); l.addStretch(); self.status_label=QLabel('Готово · Mouse 5 активен'); self.status_label.setObjectName('statusLine'); l.addWidget(self.status_label)
        return w

    def make_dictionary(self):
        w,l=self.page_shell('REFERENCE  /  02','Словарь','Быстрый поиск слова вручную, если оно не находится на экране.')
        card=QFrame(); card.setObjectName('panel'); cl=QVBoxLayout(card); self.dict_input=QLineEdit(); self.dict_input.setPlaceholderText('Например, figure out'); self.dict_input.returnPressed.connect(self.manual_lookup); cl.addWidget(self.dict_input)
        b=QPushButton('Найти значение'); b.setObjectName('primary'); b.clicked.connect(self.manual_lookup); cl.addWidget(b)
        self.dict_result=QLabel('Здесь появится перевод и объяснение.'); self.dict_result.setWordWrap(True); self.dict_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse); cl.addWidget(self.dict_result); l.addWidget(card); l.addStretch(); return w

    def make_history(self):
        w,l=self.page_shell('ACTIVITY  /  03','История','Слова и контекст, которые ты недавно открывала.')
        self.history_list=QListWidget(); self.history_list.itemDoubleClicked.connect(self.open_history_item); l.addWidget(self.history_list); b=QPushButton('Обновить историю'); b.clicked.connect(self.refresh_history); l.addWidget(b); return w

    def make_favorites(self):
        w,l=self.page_shell('YOUR WORDS  /  04','Избранное','Сохраняй полезные слова и возвращайся к ним позже.')
        self.fav_list=QListWidget(); self.fav_list.itemDoubleClicked.connect(self.open_favorite_item); l.addWidget(self.fav_list); b=QPushButton('Обновить избранное'); b.clicked.connect(self.refresh_favorites); l.addWidget(b); return w

    def make_settings(self):
        w,l=self.page_shell('PREFERENCES  /  05','Настройки','Настрой контекстный AI-перевод и поведение приложения.')
        card=QFrame(); card.setObjectName('panel'); form=QFormLayout(card); form.setSpacing(14)
        self.key_input=QLineEdit(self.cfg.get('ai_key','')); self.key_input.setEchoMode(QLineEdit.EchoMode.Password); self.key_input.setPlaceholderText('Вставь свой API-ключ'); form.addRow('OpenAI API key',self.key_input)
        self.model_input=QLineEdit(self.cfg.get('ai_model','gpt-4o-mini')); form.addRow('Модель',self.model_input)
        self.auto_check=QCheckBox('Запускать LingoOverlay вместе с Windows'); self.auto_check.setChecked(self.cfg.get('auto_start',False)); form.addRow('Автозапуск',self.auto_check)
        note=QLabel('AI-контекст требует собственного API-ключа OpenAI. Запросы к API могут быть платными. Без ключа используется обычный онлайн-перевод без полноценного анализа контекста. Ключ хранится локально в настройках Windows-профиля.'); note.setObjectName('muted'); note.setWordWrap(True); form.addRow('',note)
        save=QPushButton('Сохранить настройки'); save.setObjectName('primary'); save.clicked.connect(self.save_settings); form.addRow('',save); l.addWidget(card); l.addStretch(); return w

    def fill_targets(self,combo):
        for label,code in [('Русский','ru'),('English','en'),('Deutsch','de'),('Español','es'),('Français','fr'),('Italiano','it'),('Türkçe','tr')]: combo.addItem(label,code)
    def navigate(self,i):
        self.stack.setCurrentIndex(i)
        for j,b in enumerate(self.nav): b.setChecked(i==j)
        if i==2:self.refresh_history()
        if i==3:self.refresh_favorites()
    def set_status(self,s):
        if hasattr(self,'status_label'): self.status_label.setText(s)
    def change_target(self): self.cfg['target']=self.target.currentData(); save_config(self.cfg)

    def start_listener(self):
        self.listener=mouse.Listener(on_click=self.mouse_click); self.listener.daemon=True; self.listener.start()
    def mouse_click(self,x,y,button,pressed):
        if button==mouse.Button.x2 and pressed and not self.hotkey_down:
            self.hotkey_down=True; self.bus.hotkey.emit()
        elif button==mouse.Button.x2 and not pressed: self.hotkey_down=False

    def activate_word_mode(self):
        if self.overlay: self.overlay.close(); self.overlay=None
        self.hide(); QApplication.processEvents()
        screen=QGuiApplication.primaryScreen()
        if not screen:
            self.show(); return
        pix=screen.grabWindow(0)
        if pix.isNull():
            self.showNormal(); self.set_status('Не удалось захватить экран'); return
        img=pix.toImage().convertToFormat(4) # RGB32
        ptr=img.bits(); raw=bytes(ptr)
        pil=Image.frombytes('RGB',(img.width(),img.height()),raw,'raw','BGRX',img.bytesPerLine())
        try:
            data=pytesseract.image_to_data(pil,lang=self.cfg.get('ocr_lang','eng'),output_type=Output.DICT,config='--psm 11')
            boxes=[]
            geo=screen.geometry()
            for i,txt in enumerate(data['text']):
                txt=txt.strip()
                if not txt or not re.search(r'[A-Za-z]',txt): continue
                try: conf=float(data['conf'][i])
                except: conf=0
                if conf<25: continue
                x,y,w,h=map(int,(data['left'][i],data['top'][i],data['width'][i],data['height'][i]))
                line=(data['block_num'][i],data['par_num'][i],data['line_num'][i])
                boxes.append(WordBox(txt,QRect(x+geo.x(),y+geo.y(),w,h),line))
            if not boxes:
                self.showNormal(); QMessageBox.information(self,'LingoOverlay','Не удалось распознать слова на экране. Попробуй увеличить масштаб текста.'); return
            self.overlay=WordOverlay(pix,boxes,self.open_word,self.overlay_finished)
            self.set_status(f'Найдено слов: {len(boxes)} · нажми на слово или Esc')
        except Exception as ex:
            self.showNormal(); QMessageBox.warning(self,'Ошибка OCR',f'Не удалось распознать экран.\n{ex}')

    def overlay_finished(self): self.overlay=None
    def open_word(self,word,context):
        self.showNormal(); self.raise_(); self.activateWindow(); self.set_status(f'Выбрано: {word}')
        self.popup=Popup(self,word,context,self.cfg['target'],self.cfg,self.refresh_favorites)
        self.popup.adjustSize(); self.popup.move(self.frameGeometry().center()-self.popup.rect().center()); self.popup.show(); self.save_history(word,context)

    def save_history(self,word,context):
        c=connect_db(); c.execute('INSERT INTO entries(word,context) VALUES(?,?)',(word,context)); c.commit(); c.close()
    def refresh_history(self):
        self.history_list.clear(); c=connect_db(); rows=c.execute('SELECT word,context,created FROM entries ORDER BY id DESC LIMIT 200').fetchall(); c.close()
        for word,ctx,created in rows:
            it=QListWidgetItem(f'{word}   ·   {ctx}'); it.setData(Qt.ItemDataRole.UserRole,(word,ctx)); self.history_list.addItem(it)
    def refresh_favorites(self):
        if not hasattr(self,'fav_list'): return
        self.fav_list.clear(); c=connect_db(); rows=c.execute('SELECT word,context,translation FROM favorites ORDER BY word').fetchall(); c.close()
        for word,ctx,tr in rows:
            it=QListWidgetItem(f'{word}   ·   {tr}'); it.setData(Qt.ItemDataRole.UserRole,(word,ctx)); self.fav_list.addItem(it)
    def open_history_item(self,item):
        word,ctx=item.data(Qt.ItemDataRole.UserRole); self.open_word(word,ctx)
    def open_favorite_item(self,item):
        word,ctx=item.data(Qt.ItemDataRole.UserRole); self.open_word(word,ctx)
    def manual_lookup(self):
        word=self.dict_input.text().strip()
        if not word:return
        self.dict_result.setText('Ищу перевод…')
        def work():
            try:
                data=call_ai(word,word,self.cfg['target'],self.cfg)
                if data is None: data={'translation':fallback_translate(word,self.cfg['target']),'explanation':'Для AI-объяснения добавь API-ключ в настройках.'}
                text=f"{data.get('translation','')}\n\n{data.get('part_of_speech','')}\n{data.get('explanation','')}"
            except Exception as ex:text=f'Ошибка: {ex}'
            self.bus.result.emit(text)
        threading.Thread(target=work,daemon=True).start()
    def save_settings(self):
        self.cfg['ai_key']=self.key_input.text().strip(); self.cfg['ai_model']=self.model_input.text().strip() or 'gpt-4o-mini'; self.cfg['auto_start']=self.auto_check.isChecked(); save_config(self.cfg); self.sync_autostart(); QMessageBox.information(self,'Настройки','Настройки сохранены.')
    def sync_autostart(self):
        if sys.platform!='win32':return
        try:
            import winreg
            path=r'Software\\Microsoft\\Windows\\CurrentVersion\\Run'
            k=winreg.OpenKey(winreg.HKEY_CURRENT_USER,path,0,winreg.KEY_SET_VALUE)
            if self.cfg.get('auto_start') and getattr(sys,'frozen',False): winreg.SetValueEx(k,APP_NAME,0,winreg.REG_SZ,f'"{sys.executable}"')
            else:
                try:winreg.DeleteValue(k,APP_NAME)
                except FileNotFoundError:pass
            winreg.CloseKey(k)
        except Exception:pass
    def create_tray(self):
        self.tray=QSystemTrayIcon(self); self.tray.setToolTip('LingoOverlay · Mouse 5'); menu=QMenu(); menu.addAction('Открыть',self.showNormal); menu.addAction('Выбрать слово',self.activate_word_mode); menu.addSeparator(); menu.addAction('Выход',QApplication.quit); self.tray.setContextMenu(menu); self.tray.show()
    def closeEvent(self,e):
        e.ignore(); self.hide(); self.tray.showMessage('LingoOverlay','Приложение продолжает работать в системном трее.',QSystemTrayIcon.MessageIcon.Information,1800)

STYLE='''
QMainWindow,QWidget{background:#10121A;color:#F0F1F8;font-family:"Segoe UI";font-size:10pt}
#sidebar{background:#151823;border-right:1px solid #252A3A}
#brand{font-size:29pt;font-weight:750;color:#F7F6FF} #eyebrow{color:#858DA5;font-size:8pt;font-weight:700;letter-spacing:1.5px}
#navButton{background:transparent;border:0;border-radius:10px;text-align:left;padding:13px 14px;color:#AEB4C6;font-weight:600}
#navButton:hover{background:#202438;color:#F5F4FF} #navButton:checked{background:#292641;color:#C5BBFF;border-left:3px solid #9B8CFF}
#sideHint{background:#202335;border:1px solid #30334B;border-radius:12px;padding:13px;color:#C5C9D8;font-size:9pt}
#pageTitle{font-size:27pt;font-weight:700;color:#F7F7FC} #muted{color:#9BA3B8} #hero{background:#1A1D2B;border:1px solid #34324C;border-radius:18px}
#heroTitle{font-size:23pt;font-weight:700;color:#F5F2FF} #heroText{font-size:11pt;color:#ADB3C8;max-width:650px}
#featureCard,#panel{background:#171B27;border:1px solid #2A3040;border-radius:14px;padding:16px}
#cardTitle{font-size:12pt;font-weight:650;color:#E8E8F2} #statusLine{color:#929BB0;padding:8px 0}
QPushButton{background:#252A3A;border:1px solid #3A4055;border-radius:9px;padding:10px 14px;color:#E8EAF4;font-weight:600}
QPushButton:hover{background:#30364A;border-color:#565D78} QPushButton:pressed{background:#222638}
QPushButton#primary{background:#7567D9;border:1px solid #887BEA;color:white;padding:12px 18px} QPushButton#primary:hover{background:#8577EA}
QPushButton#iconButton{padding:3px 9px;font-size:16pt;background:transparent;border:0}
QLineEdit,QComboBox,QTextEdit,QListWidget{background:#111520;border:1px solid #30384B;border-radius:9px;padding:11px;color:#F0F1F8;selection-background-color:#6256B8}
QComboBox::drop-down{border:0;width:24px} QComboBox QAbstractItemView{background:#1B2030;color:#F1F1F8;selection-background-color:#6256B8}
QListWidget::item{padding:13px;border-bottom:1px solid #292F3F} QCheckBox{spacing:10px;color:#E2E4EF}
QLabel#popupTitle{font-size:20pt;font-weight:700;color:#F7F5FF} QFrame#wordPopup{background:#1A1E2B;border:1px solid #514A79;border-radius:15px}
QLabel#sentence{background:#24283A;border-radius:9px;padding:10px;color:#C9CDE0}
'''

def main():
    app=QApplication(sys.argv); app.setApplicationName(APP_NAME); app.setQuitOnLastWindowClosed(False)
    win=MainWindow(); win.show(); sys.exit(app.exec())

if __name__=='__main__': main()
