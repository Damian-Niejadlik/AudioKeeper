from pathlib import Path
import sys


def upgrade(s):
    def swap(a, b):
        nonlocal s
        if s.count(a) != 1:
            raise ValueError('Nieoczekiwana wersja pliku: ' + a.splitlines()[0][:100])
        s = s.replace(a, b, 1)

    swap('class Decision:', '''def band_position(level, low, high):
    return 2.0 * (level - low) / (high - low) - 1.0


class Decision:''')
    # Pozostawiamy wewnętrzną pozycję 0–1 dla kodu starego silnika.
    swap("NUMERIC = {\n    'lower':", "NUMERIC = {\n    'edge_start':(.80,.50,1.), 'edge_step':(50.,0.,100.),\n    'lower':")
    a=s.index("        width=c['upper']-c['lower']",s.index('class Decision:'))
    b=s.index("        tau=c['attack']",a)
    s=s[:a]+'''        edge = band_position(mean,c['lower'],c['upper'])
        near = c['edge_start'] <= abs(edge) <= 1.0
        outside = abs(edge) > 1.0
        fraction = 1.0 if outside else c['edge_step']/100.0 if near else 0.0
        factor = 1.-1./c['ratio']
        gain = (-1.0 if edge>0 else 1.0)*max(.65,2.0*factor) if fraction and factor else 0.0
        peak_over=m['peak']+attenuation-c['peak']
        if peak_over>0:
            gain=min(gain,-max(.65,peak_over))
            fraction=1.0
        step=c['step']*fraction/100.0
'''+s[b:]
    swap("volume+c['step']/100.))", "volume+step))")
    swap("volume-c['step']/100.))", "volume-step))")
    swap("return result('Podgłaśniam' if direction>0 else 'Przyciszam',target)", "return result(f\"{'Podgłaśniam' if direction>0 else 'Ściszam'} o {abs(target-volume)*100:.2f} pkt proc.\",target)")
    s=s.replace(" ('anticipation','Margines reakcji','','0 oznacza reakcję przy granicy; 0,10 zaczyna reakcję 10% szerokości zakresu wcześniej.'),\n",'').replace(" ('anticipation','Jak wcześnie zacząć korektę','','0 oznacza reakcję przy granicy; 0,10 zaczyna reakcję 10% szerokości zakresu wcześniej.'),\n",'')
    swap("    def bounds(self):\n        c = self.c", "    def bounds(self):\n        if self.drag: return self.drag[1]\n        c = self.c")
    a=s.index('    def mousePressEvent',s.index('class LivePlot')); b=s.index('\n\nGROUPS =',a)
    s=s[:a]+'''    scale_fixed = pyqtSignal(float, float)

    def mousePressEvent(self,e):
        if e.button()!=Qt.MouseButton.LeftButton or not self.box().contains(e.position()): return
        y=e.position().y(); c=self.c
        key=min(('lower','upper'),key=lambda k:abs(y-self.y(c[k])))
        if abs(y-self.y(c[key]))>9 and not self.y(c['upper']) <= y <= self.y(c['lower']): return
        if abs(y-self.y(c[key]))>9: key='band'
        self.drag=(key,self.bounds(),y,c['lower'],c['upper'])
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self,e):
        if not self.drag: return
        key,(a,b),y,low,high=self.drag
        delta=round((y-e.position().y())*(b-a)/self.box().height(),2)
        if key=='band':
            delta=max(-110-low,min(-1-high,delta))
            self.changed.emit(low+delta,high+delta)
        elif key=='lower': self.changed.emit(max(-110,min(low+delta,high-3)),high)
        else: self.changed.emit(low,min(-1,max(high+delta,low+3)))

    def mouseReleaseEvent(self,e):
        if e.button()!=Qt.MouseButton.LeftButton or not self.drag: return
        key,(a,b),_,low,high=self.drag
        self.drag=None; self.unsetCursor()
        if key=='band' and self.c['auto_scale'] and abs(self.c['lower']-low)>1e-6:
            self.scale_fixed.emit((a+b)/2,b-a)
        self.update()
'''+s[b:]
    swap('self.plot.changed.connect(self.set_range);',"self.plot.changed.connect(self.set_range); self.plot.scale_fixed.connect(lambda center,span:self.change({'auto_scale':False,'center':center,'span':span}));")
    s=s.replace("'Włącz regulację',lambda:self.worker.command('toggle')", "'Włącz',lambda:self.worker.command('toggle')")
    swap("self.power.setEnabled(d['enabled'] or (d['ready'] and d['fresh'])); self.power.setText('Wyłącz regulację' if d['enabled'] else 'Włącz regulację')",'''self.power.setEnabled(d['enabled'] or d['ready'])
        self.power.setText('Wyłącz' if d['enabled'] else 'Włącz')
        self.power.setAccessibleName('Wyłącz regulację' if d['enabled'] else 'Włącz regulację')
        color='#df5368' if d['enabled'] else '#62dbb6'
        if getattr(self,'_power_color',None)!=color:
            self._power_color=color
            self.power.setStyleSheet(f'QPushButton#primary {{background:{color};color:#101820;}} QPushButton#primary:disabled {{background:#26374a;color:#adbad0;}}')
        edge=band_position(d['mean'],c['lower'],c['upper'])
        self.band_score.setText(f"Pozycja w paśmie: {edge:+.2f}  ·  −1 dół / 0 środek / +1 góra" if active else 'Pozycja w paśmie: —')''')
    swap("self.metrics=QLabel();", "self.band_score=self.label(vl,'Pozycja w paśmie: —'); self.metrics=QLabel();")
    s=s.replace("'Docelowy poziom dźwięku'", "'Jak głośno ma być?'",1).replace("self.label(side,'Zakres głośności',True)","self.label(side,'Jak głośno ma być?',True)")
    swap("Poniżej zielonego pasa aplikacja może podgłośnić, powyżej — ściszyć. Możesz też przeciągnąć jego krawędzie na mierniku.", "Zielony pas to Twój wygodny przedział. Złap środek pasa, żeby przesunąć go w całości, albo krawędź, żeby zmienić tylko jedną granicę. Punkty dźwięku to skala wykresu, nie procent suwaka Windows.")
    s=s.replace("'Za cicho poniżej',' LUFS','Ustaw dolną krawędź zielonego pasa.'", "'Dolna granica • za cicho',' pkt','Gdy dźwięk spadnie poniżej tej linii, aplikacja może go podgłośnić.'").replace("'Za głośno powyżej',' LUFS','Między granicami musi być co najmniej 3 LU.'", "'Górna granica • za głośno',' pkt','Gdy dźwięk przekroczy tę linię, aplikacja może go ściszyć. Minimum między granicami: 3 pkt.'")
    s=s.replace("self.spin(-108.5,-2.5,' LUFS')", "self.spin(-108.5,-2.5,' pkt')").replace("self.spin(3,109,' LU')", "self.spin(3,109,' pkt')").replace("'Środek docelowy'","'Wygodny poziom'").replace("'Szerokość tolerancji'","'Ile zmian jest OK?'")
    swap('        self.center.valueChanged.connect(self.from_center);', "        self.label(tl,'Przykład: poziom −35 i szerokość 10 pkt daje granice −40 i −30.')\n        self.center.valueChanged.connect(self.from_center);")
    swap("        self.label(l,'Zaawansowane · kliknij grupę, aby ją rozwinąć',True)",'''        self.label(l,'Zaawansowane · kliknij grupę, aby ją rozwinąć',True)
        near=self.accordion(l,'Delikatna korekta przy granicach') if hasattr(self,'accordion') else l
        self.field(near,'edge_start','Od jak blisko granicy reagować','','0,80 oznacza korektę od −0,80 w dół lub +0,80 w górę, zanim dźwięk opuści pas.')
        self.inputs['edge_start'].setSingleStep(.05)
        self.field(near,'edge_step','Jaka część skoku przy granicy',' %','50% przy skoku 4 pkt proc. zmienia suwak o 2 pkt proc. Ustaw 0%, aby regulować dopiero poza pasem.')''')
    s=s.replace("'Dźwięk z Windows  ·  '","'Punkty dźwięku  ·  '").replace("'LUFS  ·  '+self.phase", "'Punkty dźwięku  ·  '+self.phase")
    return s


if __name__=='__main__':
    p=Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).with_name('audiokeeper.py')
    try:
        raw = p.read_bytes()
        source = raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
        new = upgrade(source)
        compile(new, str(p), 'exec')
        backup=p.with_name(p.stem+'.przed_korekta.py')
        if not backup.exists(): backup.write_bytes(raw)
        tmp=p.with_suffix('.aktualizacja.tmp'); tmp.write_text(new,encoding='utf-8'); tmp.replace(p)
        print('Zaktualizowano:',p,'| Kopia:',backup)
    except (OSError,ValueError,SyntaxError) as exc:
        raise SystemExit(f'Nie zastosowano aktualizacji: {exc}')