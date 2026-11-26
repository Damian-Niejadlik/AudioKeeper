LOGO = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><defs><linearGradient id="a" x2="1" y2="1" gradientUnits="objectBoundingBox"><stop stop-color="#56f0c0"/><stop offset="1" stop-color="#55aaff"/></linearGradient></defs><path d="M64 8 110 27v34c0 27-17 46-46 59C35 107 18 88 18 61V27Z" fill="#101c2c" stroke="url(#a)" stroke-width="7"/><path d="M33 65h12l9-18 12 33 11-26 7 11h11" fill="none" stroke="url(#a)" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/></svg>'
from pathlib import Path
import re
import sys

p = Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).with_name('audiokeeper.py')
s = p.read_text(encoding='utf-8-sig')
def swap(a,b):
    global s
    if a not in s: raise SystemExit('Nie pasuje do poprzedniego audiokeeper.py: '+a[:85])
    s=s.replace(a,b,1)

if 'class LivePlot' not in s or 'class Window(QMainWindow)' not in s:
    raise SystemExit('Wskaż poprzedni audiokeeper.py, nie main.py.')
swap('class LivePlot(QWidget):', '''from PyQt6.QtCore import QByteArray, QPropertyAnimation, QEasingCurve
from PyQt6.QtGui import QPalette
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QGraphicsOpacityEffect

LOGO = __LOGO__

def brand(size):
    pix=QPixmap(size,size); pix.fill(Qt.GlobalColor.transparent)
    painter=QPainter(pix)
    QSvgRenderer(QByteArray(LOGO.encode())).render(painter)
    painter.end()
    return pix

def fade(widget):
    old=getattr(widget,'_fade',None)
    if old:
        old.stop(); old.deleteLater()
    effect=QGraphicsOpacityEffect(widget); widget.setGraphicsEffect(effect)
    animation=QPropertyAnimation(effect,b'opacity',widget)
    widget._fade=animation
    animation.setDuration(180); animation.setStartValue(.62); animation.setEndValue(1.)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.finished.connect(lambda:widget.setGraphicsEffect(None))
    animation.finished.connect(animation.deleteLater)
    animation.finished.connect(lambda:setattr(widget,'_fade',None))
    animation.start()

class LivePlot(QWidget):'''.replace('__LOGO__',repr(LOGO)))
style='''
QWidget {background:#0b111a;color:#e6eef9;font:14px "Segoe UI";}
QLabel,QCheckBox,QFrame#stepper {background:transparent;}
QFrame#card {background:#111c2b;border:1px solid #243650;border-radius:16px;}
QScrollArea,QTabWidget::pane {border:0;}
QPushButton,QComboBox,QDoubleSpinBox {background:#17263a;color:#e6eef9;border:1px solid #354d69;border-radius:8px;padding:8px;}
QPushButton:hover,QComboBox:hover {background:#223954;border-color:#6787ad;}
QPushButton:focus,QComboBox:focus,QDoubleSpinBox:focus {border-color:#62dbb6;}
QPushButton:disabled,QComboBox:disabled,QDoubleSpinBox:disabled {color:#8999b1;background:#172031;}
QPushButton#primary {background:#62dbb6;color:#07261e;font-weight:700;}
QPushButton#primary:disabled {background:#26374a;color:#adbad0;}
QPushButton#stepButton {padding:4px;font-size:19px;font-weight:700;}
QPushButton#accordion {text-align:left;padding:12px;background:#152439;}
QPushButton#accordion:hover,QPushButton#accordion:checked {background:#203751;}
QComboBox QAbstractItemView {background:#17263a;color:#e6eef9;selection-background-color:#325276;}
QTabBar::tab {padding:10px 18px;color:#b7c7dc;border-bottom:2px solid transparent;}
QTabBar::tab:selected {color:#84efd0;border-bottom-color:#62dbb6;background:#142437;}
QToolTip {background:#152439;color:#e6eef9;border:1px solid #354d69;}
'''
s=re.sub(r'STYLE = """.*?"""',lambda _: 'STYLE = """'+style+'"""',s,count=1,flags=re.S)
lo=s.index('    def paintEvent',s.index('class LivePlot')); hi=s.index('    def mousePressEvent',lo)
plot=s[lo:hi]
for a,b in {'#ffffff':'#111c2b','#171e2c':'#111c2b','#f4f7fd':'#0b1522','#101724':'#0b1522','#dcefe7':'#163933','#17362e':'#163933','#dbe4f2':'#273952','#28364c':'#273952','#536683':'#b2c3db','#a7b7ce':'#b2c3db','#31816c':'#83e8c6','#61d7ac':'#83e8c6','#2955df':'#70bcff','#79b8ff':'#70bcff'}.items(): plot=plot.replace(a,b)
plot=plot.replace("'LUFS  ·  '+self.phase", "'Dźwięk z Windows  ·  '+self.phase")
plot=plot.replace("'Góra' if key=='upper' else 'Dół'", "'Za głośno' if key=='upper' else 'Za cicho'")
s=s[:lo]+plot+s[hi:]
s=s.replace("'font-size:36px;font-weight:700;color:#234ed1;'","'font-size:32px;font-weight:700;color:#70bcff;'").replace("'font-size:36px;font-weight:700;color:#a2ceff;'","'font-size:32px;font-weight:700;color:#70bcff;'").replace("'color:#475b78;'","'color:#b2c3db;'").replace("'color:#a7b7ce;'","'color:#b2c3db;'")
swap("title=QLabel('AudioKeeper');", "mark=QLabel(); mark.setPixmap(brand(44)); header.addWidget(mark)\n        self.setWindowIcon(QIcon(brand(128)))\n        title=QLabel('AudioKeeper');")
swap("self.tabs.addTab(dashboard,'Na żywo')", "self.tabs.addTab(dashboard,'Pulpit')\n        self.tabs.currentChanged.connect(lambda i:fade(self.tabs.widget(i)) if i>=0 else None)")
swap("range_card, side=self.card(); range_card.setMinimumWidth(270); grid.addWidget(range_card,2)", """right=QScrollArea(); right.setWidgetResizable(True); right.setMinimumWidth(300); grid.addWidget(right,2)
        range_card, side=self.card(); right.setWidget(range_card)
        self.label(side,'Głośność Windows (%)',True)
        self.volume_now=self.label(side,'— %')
        self.label(side,'Ustaw, jak nisko i wysoko aplikacja może przesuwać suwak Windows oraz o ile go zmienia za jednym razem.')
        for key,name,unit in [('minimum','Najniżej',' %'),('maximum','Najwyżej',' %'),('step','Skok suwaka',' pkt proc.')]:
            self.field(side,key,name,unit,'')""")
swap("self.label(side,'Zakres głośności',True)", "self.label(side,'Docelowy poziom dźwięku',True)")
swap("two=QWidget(); tl=QVBoxLayout(two); modes.addTab(two,'Środek i szerokość')", "two=QWidget(); tl=QVBoxLayout(two); modes.addTab(two,'Środek i szerokość')\n        modes.currentChanged.connect(lambda i:fade(modes.widget(i)) if i>=0 else None)")
swap("l=self.label(tl,name); l.setBuddy(w); w.setAccessibleName(name); tl.addWidget(w)","l=self.label(tl,name); l.setBuddy(w); w.setAccessibleName(name); self.stepper(tl,w)")
swap("layout.addWidget(w); self.label(layout,desc)","self.stepper(layout,w)\n        if desc: self.label(layout,desc)")
swap("    def check(self,layout,text,key):",'''    def stepper(self,layout,spin):
        spin.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        row=QFrame(); row.setObjectName('stepper'); l=QHBoxLayout(row)
        l.setContentsMargins(0,0,0,0); l.setSpacing(6); layout.addWidget(row)
        for symbol,action,name in [('−',spin.stepDown,'Zmniejsz'),('+',spin.stepUp,'Zwiększ')]:
            b=QPushButton(symbol); b.setObjectName('stepButton'); b.setFixedWidth(40)
            b.setAccessibleName(name+' — '+spin.accessibleName()); b.setToolTip(b.accessibleName())
            b.setAutoRepeat(True); b.clicked.connect(action)
            if symbol=='−': l.addWidget(b); l.addWidget(spin,1)
            else: l.addWidget(b)
        spin._stepper_row=row

    def accordion(self,layout,title):
        toggle=QPushButton('▸  '+title); toggle.setObjectName('accordion')
        toggle.setCheckable(True); layout.addWidget(toggle)
        frame,inside=self.card(); layout.addWidget(frame); frame.hide()
        def expand(on):
            toggle.setText(('▾  ' if on else '▸  ')+title)
            frame.setVisible(on)
            if on: fade(frame)
        toggle.toggled.connect(expand)
        return inside

    def check(self,layout,text,key):''')
a=s.index('        for title,fields in GROUPS.items():'); b=s.index('        self.tap=QComboBox()',a)
s=s[:a]+'''        for title,fields in GROUPS.items():
            if title=='Granice głośności Windows': continue
            title={'Cisza i powrót dźwięku':'Co robić podczas ciszy','Reakcja regulatora':'Jak szybko zmieniać głośność','Wygląd miernika':'Ruch i skala wykresu'}.get(title,title)
            layout=self.accordion(l,title)
            for f in fields: self.field(layout,*f)
        layout=self.accordion(l,'Skąd aplikacja odczytuje dźwięk')
'''+s[b:]
swap("self.status.setText(f\"{d['status']}","self.volume_now.setText(f\"Teraz: {d['volume']:.0%}\" if d['ready'] else 'Teraz: —')\n        self.status.setText(f\"{d['status']}")
s=s.replace("f\"{self.plot.value:.1f} LUFS\" if active and self.plot.value is not None else '— LUFS'", "f\"{self.plot.value:.1f} · poziom dźwięku\" if active and self.plot.value is not None else 'Brak odczytu dźwięku'")
s=s.replace('Próg ciszy','Kiedy uznać, że jest cicho').replace('Próg wznowienia','Jak wyraźny ma być powrót dźwięku').replace('Ignoruj drobne wahania','Pomijaj małe zmiany').replace('Próg reakcji na szczyty','Kiedy reagować na nagły skok').replace('Margines reakcji','Jak wcześnie zacząć korektę')
s=s.replace("self.inputs[k].setEnabled(not c['auto_scale'])", "self.inputs[k]._stepper_row.setEnabled(not c['auto_scale'])")
swap("app=QApplication(sys.argv);app.setQuitOnLastWindowClosed(False)",'''app=QApplication(sys.argv);app.setQuitOnLastWindowClosed(False)
    app.setStyle('Fusion'); app.setStyleSheet(STYLE); app.setWindowIcon(QIcon(brand(128)))
    palette=QPalette()
    for role,color in [('Window','#0b111a'),('WindowText','#e6eef9'),('Base','#111c2b'),('Text','#e6eef9'),('Button','#17263a'),('ButtonText','#e6eef9'),('Highlight','#325276'),('HighlightedText','#ffffff')]:
        palette.setColor(getattr(QPalette.ColorRole,role),QColor(color))
    app.setPalette(palette)''')
compile(s,str(p),'exec')
backup=p.with_name(p.stem+'.backup.py')
if not backup.exists(): backup.write_bytes(p.read_bytes())
tmp=p.with_suffix('.tmp'); tmp.write_text(s,encoding='utf-8'); tmp.replace(p)
print('Zaktualizowano:',p,'| Kopia zapasowa:',backup)