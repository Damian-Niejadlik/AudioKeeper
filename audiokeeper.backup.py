"""AudioKeeper — Windows 10/11, Python 3.11/3.12 x64."""
import sys
import os
import json
import math
import time
import queue
import threading
import logging
from logging.handlers import RotatingFileHandler
from collections import deque
from pathlib import Path

import numpy as np
from scipy.signal import tf2sos, sosfilt
from pyloudnorm import Meter
import pyaudiowpatch as pa
import comtypes
from pycaw.pycaw import AudioUtilities
from PyQt6.QtCore import Qt, QTimer, QRectF, QPointF, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QIcon, QAction
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QLabel,
    QPushButton, QVBoxLayout, QHBoxLayout, QGridLayout, QFrame, QScrollArea,
    QGroupBox, QDoubleSpinBox, QComboBox, QCheckBox, QSystemTrayIcon, QMenu,
    QSplitter, QTabWidget, QMessageBox)

BASE = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'AudioLevelKeeper'
BASE.mkdir(parents=True, exist_ok=True)
CONFIG = BASE / 'config.json'
LEGACY_CONFIG = BASE / 'settings_v4.json'
LOG = logging.getLogger('ALK4')
LOG.setLevel(logging.INFO)
fh = RotatingFileHandler(BASE/'audiokeeper.log', maxBytes=2000000, backupCount=3, encoding='utf-8')
fh.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
LOG.addHandler(fh)
if sys.stdout:
    LOG.addHandler(logging.StreamHandler())

# key: default, minimum, maximum
NUMERIC = {
    'lower':(-58.,-110.,-4.), 'upper':(-48.,-107.,-1.),
    'average':(1.5,.4,8.), 'silence':(-75.,-95.,-30.),
    'real':(-70.,-90.,-20.), 'hold':(1.5,.3,8.),
    'minimum':(5.,0.,90.), 'maximum':(70.,5.,95.),
    'step':(4.,1.,8.), 'down':(.4,.2,3.), 'up':(1.,.4,5.),
    'anticipation':(.10,0.,.25), 'ratio':(3.,1.,10.),
    'attack':(.12,.05,2.), 'release':(1.5,.2,8.),
    'reverse':(1.5,.3,5.), 'peak':(-6.,-24.,-1.),
    'smooth':(1.2,.2,5.), 'span':(28.,8.,120.),
    'seconds':(20.,5.,60.), 'center':(-52.,-130.,10.),
    'aspect':(2.,1.,4.)
}
DEFAULT = {key: limits[0] for key, limits in NUMERIC.items()}
DEFAULT.update(tap='pre', restore=True)

NUMERIC.update(deadband=(.6,0.,5.),visual_hold=(.6,0.,5.),fall_speed=(9.,1.,60.))
DEFAULT.update({k:NUMERIC[k][0] for k in ('deadband','visual_hold','fall_speed')})
DEFAULT.update(auto_scale=True,allow_raise=True,window_w=1150,window_h=760)

def normalize(values):
    result=dict(DEFAULT)
    for k,(_,lo,hi) in NUMERIC.items():
        try:
            x=float(values.get(k,result[k]))
            if math.isfinite(x): result[k]=max(lo,min(hi,x))
        except (ValueError,TypeError): pass
    result['lower']=min(result['lower'],result['upper']-3.)
    result['minimum']=min(result['minimum'],result['maximum'])
    result['real']=max(result['real'],result['silence']+3.)
    result['tap']='post' if values.get('tap')=='post' else 'pre'
    result['restore']=values.get('restore',True) is True
    for k in ('auto_scale','allow_raise'):
        result[k]=values.get(k,True) is True
    for k,lo,hi in [('window_w',790,3840),('window_h',570,2160)]:
        v=values.get(k,DEFAULT[k]); result[k]=max(lo,min(hi,v)) if type(v) is int else DEFAULT[k]
    return result

def load():
    try:
        path = CONFIG if CONFIG.exists() else LEGACY_CONFIG
        data=json.loads(path.read_text(encoding='utf-8'))
        return normalize(data if isinstance(data,dict) else {})
    except FileNotFoundError: return dict(DEFAULT)
    except Exception:
        LOG.exception('Odczyt konfiguracji')
        return dict(DEFAULT)

class Shared:
    def __init__(self,config):
        self.lock=threading.Lock()
        self.config=dict(config)
        self.history=deque(maxlen=1800)
        self.data=dict(enabled=False,volume=0.,muted=False,ready=False,
            output=-120.,mean=-120.,rms=-120.,short=-120.,peak=-120.,
            position=0.,status='Łączenie z Windows Audio…',reason='',
            device='',fresh=False)
    def settings(self):
        with self.lock: return dict(self.config)
    def configure(self,changes):
        with self.lock:
            self.config=normalize({**self.config,**changes})
            return dict(self.config)
    def publish(self,**values):
        with self.lock: self.data.update(values)
    def snapshot(self):
        with self.lock: return dict(self.data),list(self.history)
    def record(self,now,output,mean):
        with self.lock: self.history.append((now,output,mean))

class Analyzer:
    def __init__(self,rate,channels):
        if channels not in (1,2):
            raise RuntimeError('Ustaw wyjście Windows na mono lub stereo; ta wersja nie mierzy surround.')
        self.rate=rate
        self.channels=channels
        self.filters=[]
        meter=Meter(rate,filter_class='DeMan')
        for f in meter._filters.values():
            sos=tf2sos(f.b,f.a)
            self.filters.append([sos,np.zeros((len(sos),2,channels))])
        self.blocks=deque()
        self.duration=0.
    def process(self,data,window):
        x=np.frombuffer(data,dtype=np.float32).reshape(-1,self.channels).astype(np.float64)
        if not x.size or not np.isfinite(x).all():
            raise RuntimeError('Nieprawidłowy bufor audio')
        rms=10.*math.log10(max(float(np.mean(x*x)),1e-15))
        peak=20.*math.log10(max(float(np.max(np.abs(x))),1e-12))
        y=x
        for item in self.filters:
            y,item[1]=sosfilt(item[0],y,axis=0,zi=item[1])
        energy=float(np.sum(np.mean(y*y,axis=0)))
        dt=len(x)/self.rate
        self.blocks.append((dt,energy))
        self.duration+=dt
        while self.blocks and self.duration-self.blocks[0][0]>=9.:
            self.duration-=self.blocks.popleft()[0]
        def level(seconds):
            remaining=seconds
            numerator=length=0.
            for duration,e in reversed(self.blocks):
                use=min(duration,remaining)
                numerator+=use*e
                length+=use
                remaining-=use
                if remaining<=0: break
            return -.691+10.*math.log10(max(numerator/max(length,1e-9),1e-15))
        return dict(fast=level(.4),average=level(window),short=level(3.),rms=rms,peak=peak)

class Decision:
    """Czysta logika regulatora; bez Qt, COM i odczytu kontrolek."""
    def __init__(self): self.reset()
    def reset(self):
        self.hold_until=None
        self.active_since=0.
        self.active_volume=0.
        self.last_step=-1e9
        self.last_direction=0
        self.reverse_until=0.
        self.filtered=0.
        self.evidence_since=None
        self.evidence_direction=0
    def decide(self,now,dt,c,m,volume,muted,fresh,attenuation):
        output=m['fast']+attenuation
        mean=m['average']+attenuation
        position=(mean-c['lower'])/(c['upper']-c['lower'])
        def result(reason,target=None):
            return dict(output=output,mean=mean,position=position,reason=reason,target=target)
        if not fresh:
            self.reset()
            return result('Brak świeżych pakietów audio — głośność zamrożona')
        if muted or volume<=.001:
            self.reset()
            return result('Windows wyciszony — nie odciszam automatycznie')
        if m['rms']<c['silence']:
            self.reset()
            return result(f"Cisza: RMS {m['rms']:.1f} < {c['silence']:.1f} dBFS")
        if self.hold_until is None:
            if m['rms']<c['real']:
                return result(f"Czekam na dźwięk: RMS {m['rms']:.1f} < {c['real']:.1f} dBFS")
            self.hold_until=now+c['hold']
            self.active_since=self.hold_until
            self.active_volume=volume
        if now<self.hold_until:
            return result(f'Powrót dźwięku — HOLD {self.hold_until-now:.1f} s')
        width=c['upper']-c['lower']
        low=c['lower']+width*c['anticipation']
        high=c['upper']-width*c['anticipation']
        gain=0.
        factor=1.-1./c['ratio']
        if mean>high: gain=-(mean-high)*factor
        elif mean<low: gain=(low-mean)*factor
        peak_over=m['peak']+attenuation-c['peak']
        if peak_over>0: gain=min(gain,-peak_over)
        tau=c['attack'] if gain<self.filtered else c['release']
        alpha=1.-math.exp(-max(0.,dt)/max(.05,tau))
        self.filtered+=alpha*(gain-self.filtered)
        # Wewnątrz strefy nie kontynuujemy korekty ze starego błędu.
        if gain==0:
            self.filtered=0.
            self.evidence_direction=0
            self.evidence_since=None
            return result('Poziom w strefie stabilnej — bez zmian')
        direction=1 if gain>0 else -1
        if direction>0 and not c['allow_raise']:
            return result('Tryb tylko ściszania: podgłaśnianie wyłączone')
        if direction>0 and m['rms']<c['real']:
            return result('Sygnał poniżej progu realnego dźwięku — wzrost zablokowany')
        if abs(self.filtered)<.45 or self.filtered*direction<=0:
            return result('Wygładzanie reakcji — odchylenie jeszcze zbyt małe')
        if direction!=self.evidence_direction:
            self.evidence_direction=direction
            self.evidence_since=now
        dwell=.15 if direction<0 else .45
        if peak_over<=0 and now-(self.evidence_since or now)<dwell:
            return result('Potwierdzam trwałe odchylenie średniej')
        if direction!=self.last_direction and now<self.reverse_until:
            return result('Blokada zmiany kierunku — ochrona przed pompowaniem')
        interval=c['down'] if direction<0 else c['up']
        if now-self.last_step<interval:
            return result('Oczekiwanie na następny krok regulacji')
        if direction>0 and now-self.active_since<2. and volume>=self.active_volume+c['step']/100.-.001:
            return result('Limit jednego kroku wzrostu w pierwszych 2 s po HOLD')
        if direction>0:
            target=max(volume,min(c['maximum']/100.,volume+c['step']/100.))
        else:
            target=min(volume,max(c['minimum']/100.,volume-c['step']/100.))
        if abs(target-volume)<.001:
            return result('Osiągnięto limit Windows — sprawdź minimum/maksimum')
        self.last_step=now
        self.last_direction=direction
        self.reverse_until=now+c['reverse']
        self.filtered=0.
        return result('Podgłaśniam' if direction>0 else 'Przyciszam',target)

class Worker(threading.Thread):
    def __init__(self,shared):
        super().__init__(daemon=True)
        self.shared=shared
        self.commands=queue.Queue()
        self.stop_event=threading.Event()
        self.enabled=False
        self.original=None
        self.logic=Decision()
        self.test_restore=None
    def command(self,name): self.commands.put(name)
    def set_volume(self,endpoint,value):
        if not math.isfinite(value) or not 0.<=value<=1.:
            raise ValueError('Nieprawidłowy poziom głośności')
        endpoint.SetMasterVolumeLevelScalar(float(value),None)
        actual=float(endpoint.GetMasterVolumeLevelScalar())
        if abs(actual-value)>.025:
            raise RuntimeError(f'Windows nie potwierdził zmiany: żądano {value*100:.0f}%, odczyt {actual*100:.0f}%')
        return actual
    def restore(self,endpoint,force=False):
        if self.original is not None and (force or self.shared.settings()['restore']):
            value,mute=self.original
            self.set_volume(endpoint,value)
            endpoint.SetMute(mute,None)
        self.original=None
    def handle(self,endpoint):
        now=time.monotonic()
        if self.test_restore is not None and now>=self.test_restore[0]:
            _,value=self.test_restore
            self.set_volume(endpoint,value)
            self.test_restore=None
            self.shared.publish(reason='Test zakończony — przywrócono początkowy poziom')
        while True:
            try: cmd=self.commands.get_nowait()
            except queue.Empty: break
            if cmd=='toggle':
                if self.test_restore is not None: continue
                self.enabled=not self.enabled
                self.logic.reset()
                if self.enabled:
                    self.original=(float(endpoint.GetMasterVolumeLevelScalar()),bool(endpoint.GetMute()))
                else: self.restore(endpoint)
            elif cmd=='mute':
                endpoint.SetMute(not bool(endpoint.GetMute()),None)
                self.logic.reset()
            elif cmd=='restore':
                self.enabled=False
                self.restore(endpoint,True)
                self.logic.reset()
            elif cmd=='test' and not self.enabled and self.test_restore is None:
                current=float(endpoint.GetMasterVolumeLevelScalar())
                if current<=.001:
                    self.shared.publish(reason='Podnieś ręcznie Windows powyżej 0%, aby wykonać test')
                else:
                    actual=self.set_volume(endpoint,max(0.,current-.04))
                    self.test_restore=(now+1.,current)
                    self.shared.publish(reason=f'Test sterowania: {current*100:.0f}% → {actual*100:.0f}% → powrót za 1 s')
            self.shared.publish(enabled=self.enabled)
    def run(self):
        comtypes.CoInitialize()
        endpoint=None
        audio=stream=None
        packets=queue.Queue(maxsize=12)
        analyzer=None
        last_packet=0.
        last_update=last_check=time.monotonic()
        retry=0.
        sample=dict(fast=-120.,average=-120.,short=-120.,rms=-120.,peak=-120.)
        device_id=None
        peak_memory=-120.
        def close_capture():
            nonlocal audio,stream,analyzer,last_packet
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception: LOG.exception('Zamykanie strumienia')
                stream=None
            if audio is not None:
                audio.terminate()
                audio=None
            analyzer=None
            last_packet=0.
            while True:
                try: packets.get_nowait()
                except queue.Empty: break
        try:
            while not self.stop_event.wait(.015):
                now=time.monotonic()
                try:
                    if endpoint is None:
                        device=AudioUtilities.GetSpeakers()
                        if device is None: raise RuntimeError('Brak domyślnego wyjścia Windows')
                        endpoint=device.EndpointVolume
                        device_id=device.id
                        self.shared.publish(ready=True)
                    self.handle(endpoint)
                    if now-last_check>2.:
                        current=AudioUtilities.GetSpeakers()
                        if current is None or current.id!=device_id:
                            self.enabled=False
                            self.restore(endpoint)
                            close_capture()
                            endpoint=None
                            self.logic.reset()
                            self.shared.publish(ready=False,enabled=False,status='Zmieniono urządzenie — ponowne połączenie')
                            continue
                        last_check=now
                    if stream is None and now>=retry:
                        try:
                            audio=pa.PyAudio()
                            info=audio.get_default_wasapi_loopback()
                            rate=int(info['defaultSampleRate'])
                            channels=int(info['maxInputChannels'])
                            analyzer=Analyzer(rate,channels)
                            def callback(data,frames,timing,flags):
                                item=(time.monotonic(),data)
                                try: packets.put_nowait(item)
                                except queue.Full:
                                    try:
                                        packets.get_nowait()
                                        packets.put_nowait(item)
                                    except (queue.Empty,queue.Full): pass
                                return (None,pa.paContinue)
                            stream=audio.open(format=pa.paFloat32,channels=channels,rate=rate,input=True,
                                input_device_index=info['index'],frames_per_buffer=1024,stream_callback=callback)
                            self.shared.publish(device=info['name'])
                        except Exception as exc:
                            LOG.exception('Otwarcie WASAPI')
                            close_capture()
                            retry=now+3.
                            self.shared.publish(status='Błąd przechwytywania audio',reason=str(exc))
                    if stream is not None:
                        for _ in range(12):
                            try: stamp,data=packets.get_nowait()
                            except queue.Empty: break
                            if now-stamp>.4: continue
                            # Reset filtrów i średnich po przerwie w pakietach.
                            if last_packet and stamp-last_packet>.5:
                                analyzer=Analyzer(analyzer.rate,analyzer.channels)
                            sample=analyzer.process(data,self.shared.settings()['average'])
                            last_packet=stamp
                            peak_memory=max(peak_memory,sample['peak'])
                        if not stream.is_active():
                            close_capture()
                            retry=now+1.
                    if now-last_update<.1: continue
                    dt=now-last_update
                    last_update=now
                    c=self.shared.settings()
                    volume=float(endpoint.GetMasterVolumeLevelScalar())
                    muted=bool(endpoint.GetMute())
                    db_value=float(endpoint.GetMasterVolumeLevel())
                    _,db_max,_=endpoint.GetVolumeRange()
                    attenuation=db_value-db_max if c['tap']=='pre' else 0.
                    fresh=now-last_packet<.4
                    m=dict(sample)
                    m['peak']=peak_memory if peak_memory>-119 else sample['peak']
                    peak_memory=-120.
                    result=self.logic.decide(now,dt,c,m,volume,muted,fresh,attenuation) if self.enabled else dict(
                        output=m['fast']+attenuation,mean=m['average']+attenuation,
                        position=(m['average']+attenuation-c['lower'])/(c['upper']-c['lower']),target=None,
                        reason='Włącz regulację, aby automatycznie zmieniać Windows')
                    if self.enabled and result['target'] is not None:
                        old=volume
                        volume=self.set_volume(endpoint,result['target'])
                        result['reason']+=f' • Windows {old*100:.0f}% → {volume*100:.0f}%'
                        LOG.info(result['reason'])
                    status='REGULACJA WŁĄCZONA' if self.enabled else 'TYLKO POMIAR'
                    if stream is None: status='BRAK PRZECHWYTYWANIA AUDIO'
                    self.shared.publish(enabled=self.enabled,volume=volume,muted=muted,ready=True,fresh=fresh,
                        output=result['output'],mean=result['mean'],position=result['position'],
                        rms=m['rms'],short=m['short'],peak=m['peak'],status=status,
                        **({'reason':result['reason']} if self.test_restore is None else {}))
                    if fresh: self.shared.record(now,result['output'],result['mean'])
                except Exception as exc:
                    LOG.exception('Błąd silnika')
                    self.enabled=False
                    self.logic.reset()
                    self.shared.publish(enabled=False,ready=False,status='BŁĄD WINDOWS AUDIO',reason=str(exc))
                    if endpoint is not None:
                        try: self.restore(endpoint)
                        except Exception: LOG.exception('Przywracanie po błędzie')
                    endpoint=None
                    self.stop_event.wait(1.)
        finally:
            close_capture()
            if endpoint is not None:
                try:
                    if self.test_restore is not None: self.set_volume(endpoint,self.test_restore[1])
                    self.restore(endpoint)
                except Exception: LOG.exception('Przywracanie przy wyjściu')
            endpoint=None
            comtypes.CoUninitialize()


# Interfejs i ustawienia widoku
STYLE = """
QWidget {
    background: #10141e;
    color: #e7edf7;
    font: 14px "Segoe UI";
}
QLabel, QCheckBox {
    background: transparent;
}
QFrame#card, QScrollArea {
    background: #171e2c;
    border: 1px solid #2b374d;
    border-radius: 14px;
}
QPushButton, QComboBox, QDoubleSpinBox {
    background: #1d2739;
    color: #e7edf7;
    border: 1px solid #374761;
    border-radius: 7px;
    padding: 7px;
    selection-background-color: #3063ac;
    selection-color: white;
}
QPushButton:hover, QComboBox:hover {
    background: #293750;
    border-color: #55739c;
}
QPushButton:focus, QComboBox:focus, QDoubleSpinBox:focus {
    border-color: #79b8ff;
}
QPushButton:disabled, QComboBox:disabled, QDoubleSpinBox:disabled {
    background: #151c28;
    color: #8291a8;
    border-color: #283449;
}
QPushButton#primary {
    background: #79b8ff;
    color: #091522;
    border-color: #79b8ff;
    font-weight: 600;
}
QPushButton#primary:hover {
    background: #a2ceff;
}
QPushButton#primary:disabled {
    background: #29374c;
    color: #9eacc1;
    border-color: #35455e;
}
QComboBox QAbstractItemView {
    background: #1d2739;
    color: #e7edf7;
    selection-background-color: #3063ac;
    selection-color: white;
    border: 1px solid #374761;
}
QTabBar::tab {
    padding: 10px 18px;
    background: #182132;
    color: #afbdd2;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:hover {
    background: #222f45;
}
QTabBar::tab:selected {
    background: #222f45;
    color: #a2ceff;
    border-bottom-color: #79b8ff;
}
QTabWidget::pane {
    border: 0;
}
QScrollBar:vertical {
    background: #131a27;
    width: 12px;
}
QScrollBar::handle:vertical {
    background: #3c506e;
    min-height: 28px;
    border-radius: 6px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
"""

PRESETS = {'Własny': None, 'Ciszej (−58 do −48)':(-58.,-48.),
           'Średnio (−45 do −35)':(-45.,-35.), 'Głośniej (−38 do −30)':(-38.,-30.)}

class LivePlot(QWidget):
    changed = pyqtSignal(float, float)
    def __init__(self):
        super().__init__()
        self.setMinimumSize(360, 280)
        self.setAccessibleName('Miernik głośności na żywo')
        self.c = dict(DEFAULT)
        self.value = None
        self.target = None
        self.phase = 'Brak sygnału'
        self.quiet_since = None
        self.last = time.monotonic()
        self.drag = None

    def box(self):
        return QRectF(76, 22, max(1,self.width()-101), max(1,self.height()-65))

    def bounds(self):
        c = self.c
        if c['auto_scale']:
            return c['lower']-20, c['upper']+12
        return c['center']-c['span']/2, c['center']+c['span']/2

    def y(self, level):
        a,b = self.bounds(); r = self.box()
        return r.bottom()-(level-a)/(b-a)*r.height()

    def tick(self,d,c):
        self.c = c
        now = time.monotonic(); dt = min(.25,now-self.last); self.last = now
        floor,_ = self.bounds()
        active = d['ready'] and d['fresh'] and not d['muted'] and d['rms'] > c['silence']
        if active:
            self.quiet_since = None
            if self.target is None or abs(d['output']-self.target) >= c['deadband']:
                self.target = d['output']
            if self.value is None: self.value = self.target
            tau = c['smooth'] if self.target >= self.value else c['smooth']*1.5
            self.value += -math.expm1(-dt/tau)*(self.target-self.value)
            self.phase = 'Pomiar na żywo'
        else:
            if self.quiet_since is None: self.quiet_since = now
            self.target = None
            if self.value is not None and now-self.quiet_since >= c['visual_hold']:
                self.value = min(self.value,max(floor,self.value-c['fall_speed']*dt))
            self.phase = 'Cisza · wskaźnik opada' if d['fresh'] else 'Brak pakietów · wskaźnik opada'
            if d['muted']: self.phase = 'Wyciszono · wskaźnik opada'
        self.update()

    def paintEvent(self,event):
        p = QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.box(); low,high = self.bounds(); c = self.c
        p.fillRect(self.rect(), QColor('#ffffff'))
        p.fillRect(r,QColor('#f4f7fd'))
        p.save(); p.setClipRect(r)
        p.fillRect(QRectF(r.left(),self.y(c['upper']),r.width(),self.y(c['lower'])-self.y(c['upper'])),QColor('#dcefe7'))
        p.restore()
        def line(y,color,width=1):
            p.setPen(QPen(QColor(color),width)); p.drawLine(QPointF(r.left(),y),QPointF(r.right(),y))
        step = 5 if high-low <= 60 else 10
        for n in range(math.ceil(low/step)*step, math.floor(high/step)*step+1,step):
            y=self.y(n); line(y,'#dbe4f2'); p.setPen(QColor('#536683'))
            p.drawText(QRectF(0,y-10,67,20),Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter,str(n))
        for key in ('lower','upper'):
            raw = self.y(c[key]); y = max(r.top()+1,min(r.bottom()-1,raw))
            line(y,'#31816c',2)
            text = f"{'Góra' if key=='upper' else 'Dół'}: {c[key]:.1f}" + (' · poza skalą' if raw != y else '')
            p.drawText(QRectF(r.left()+8,y-20,200,18),Qt.AlignmentFlag.AlignLeft,text)
        if self.value is not None:
            y=max(r.top()+4,min(r.bottom()-4,self.y(self.value)))
            line(y,'#2955df',3); p.setBrush(QColor('#2955df'))
            p.drawEllipse(QPointF(r.center().x(),y),6,6)
        p.setPen(QColor('#536683'))
        p.drawText(QPointF(r.left(),r.bottom()+24),'LUFS  ·  '+self.phase)
        p.end()

    def mousePressEvent(self,e):
        if e.button()!=Qt.MouseButton.LeftButton or not self.box().contains(e.position()): return
        key=min(('lower','upper'),key=lambda k:abs(e.position().y()-self.y(self.c[k])))
        if abs(e.position().y()-self.y(self.c[key]))<=13:
            self.drag=(key,self.bounds())

    def mouseMoveEvent(self,e):
        if not self.drag: return
        key,(a,b)=self.drag; r=self.box(); c=self.c
        level=round(b-(e.position().y()-r.top())/r.height()*(b-a),1)
        if key=='lower': self.changed.emit(max(-110,min(level,c['upper']-3)),c['upper'])
        else: self.changed.emit(c['lower'],min(-1,max(level,c['lower']+3)))

    def mouseReleaseEvent(self,e):
        self.drag=None


GROUPS = {
 'Cisza i powrót dźwięku': [
 ('silence','Próg ciszy',' dBFS','Poniżej tej wartości aplikacja nie zmienia głośności. Podnieś próg, jeśli stały szum jest traktowany jak dźwięk.'),
 ('real','Próg wznowienia',' dBFS','Dźwięk musi być co najmniej tak silny, żeby po ciszy ponownie dopuścić podgłaśnianie.'),
 ('hold','Pauza po powrocie dźwięku',' s','Daje chwilę na sprawdzenie, czy dźwięk rzeczywiście wrócił, zanim ruszy regulacja.')],
 'Granice głośności Windows': [
 ('minimum','Najniższa automatyczna głośność',' %','Regulator sam nie ściszy Windows poniżej tej wartości. Nadal możesz zrobić to ręcznie.'),
 ('maximum','Najwyższa automatyczna głośność',' %','Regulator sam nie podgłośni Windows powyżej tej wartości. Nie jest to limit głośności słuchawek.'),
 ('step','Wielkość pojedynczej zmiany',' pkt proc.','Np. przy kroku 4 regulator zmieni 30% na 34%.')],
 'Reakcja regulatora': [
 ('average','Czas uśredniania',' s','Dłuższy czas ogranicza reakcję na pojedyncze głośne słowa i efekty.'),
 ('ratio','Siła korekty','','Większa wartość zwiększa reakcję poza zakresem. Przy 1 korekta zakresu jest wyłączona; ochrona szczytów pozostaje.'),
 ('anticipation','Margines reakcji','','0 oznacza reakcję przy granicy; 0,10 zaczyna reakcję 10% szerokości zakresu wcześniej.'),
 ('attack','Narastanie ściszania',' s','Większa wartość łagodzi reakcję na nagłe skoki.'),
 ('release','Narastanie podgłaśniania',' s','Większa wartość opóźnia reakcję na cichszy fragment.'),
 ('down','Przerwa między ściszeniami',' s','Minimalny odstęp między kolejnymi krokami w dół.'),
 ('up','Przerwa między podgłośnieniami',' s','Minimalny odstęp między kolejnymi krokami w górę.'),
 ('reverse','Pauza przed zmianą kierunku',' s','Ogranicza naprzemienne ściszanie i podgłaśnianie.'),
 ('peak','Próg reakcji na szczyty',' dBFS','Daje pierwszeństwo ściszaniu po wykryciu skoku. Nie zatrzymuje pierwszego impulsu i nie zastępuje limitera.')],
 'Wygląd miernika': [
 ('smooth','Wygładzanie ruchu',' s','Większa liczba uspokaja linię bez wpływu na regulator.'),
 ('deadband','Ignoruj drobne wahania',' LU','Miernik nie zmienia celu, dopóki różnica nie osiągnie tej wartości.'),
 ('visual_hold','Zatrzymanie linii po zaniku',' s','Po wykryciu ciszy linia pozostaje chwilę na tej samej wysokości.'),
 ('fall_speed','Tempo opadania',' LU/s','Mniejsza wartość sprawia, że linia po ciszy opada wolniej.'),
 ('center','Środek ręcznej skali',' LUFS','Działa po wyłączeniu skali dopasowanej do zakresu.'),
 ('span','Wysokość ręcznej skali',' LU','Większa wartość pokazuje szerszy zakres poziomów.')]
}

class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.shared = Shared(load()); self.worker = Worker(self.shared)
        self.inputs={}; self.syncing=False; self.quitting=False
        self.setWindowTitle('AudioKeeper · głośność pod kontrolą')
        self.resize(1150,760); self.setMinimumSize(790,570); self.setStyleSheet(STYLE)
        self.saver=QTimer(self); self.saver.setSingleShot(True); self.saver.timeout.connect(self.save)
        root=QWidget(); self.setCentralWidget(root); outer=QVBoxLayout(root)
        outer.setContentsMargins(23,16,23,16); outer.setSpacing(11)
        header=QHBoxLayout(); outer.addLayout(header)
        title=QLabel('AudioKeeper'); title.setStyleSheet('font-size:28px;font-weight:700;'); header.addWidget(title)
        header.addStretch()
        self.mute=self.button(header,'Wycisz',lambda:self.worker.command('mute'))
        self.power=self.button(header,'Włącz regulację',lambda:self.worker.command('toggle')); self.power.setObjectName('primary')
        self.status=QLabel(); self.status.setWordWrap(True); outer.addWidget(self.status)
        self.tabs=QTabWidget(); outer.addWidget(self.tabs,1)
        dashboard=QWidget(); grid=QHBoxLayout(dashboard); grid.setContentsMargins(0,10,0,0)
        self.tabs.addTab(dashboard,'Na żywo')
        live,vl=self.card(); grid.addWidget(live,3)
        self.readout=QLabel('— LUFS'); self.readout.setStyleSheet('font-size:36px;font-weight:700;color:#234ed1;'); vl.addWidget(self.readout)
        self.plot=LivePlot(); self.plot.changed.connect(self.set_range); vl.addWidget(self.plot,1)
        self.metrics=QLabel(); self.metrics.setWordWrap(True); vl.addWidget(self.metrics)
        range_card, side=self.card(); range_card.setMinimumWidth(270); grid.addWidget(range_card,2)
        self.label(side,'Zakres głośności',True)
        self.label(side,'Poniżej zielonego pasa aplikacja może podgłośnić, powyżej — ściszyć. Możesz też przeciągnąć jego krawędzie na mierniku.')
        self.presets=QComboBox(); self.presets.addItems(PRESETS); self.presets.setAccessibleName('Preset zakresu'); side.addWidget(self.presets)
        self.presets.activated.connect(self.apply_preset)
        modes=QTabWidget(); side.addWidget(modes)
        one=QWidget(); ol=QVBoxLayout(one); modes.addTab(one,'Granice')
        self.field(ol,'lower','Za cicho poniżej',' LUFS','Ustaw dolną krawędź zielonego pasa.')
        self.field(ol,'upper','Za głośno powyżej',' LUFS','Między granicami musi być co najmniej 3 LU.')
        two=QWidget(); tl=QVBoxLayout(two); modes.addTab(two,'Środek i szerokość')
        self.center=self.spin(-108.5,-2.5,' LUFS'); self.width_input=self.spin(3,109,' LU')
        for name,w in [('Środek docelowy',self.center),('Szerokość tolerancji',self.width_input)]:
            l=self.label(tl,name); l.setBuddy(w); w.setAccessibleName(name); tl.addWidget(w)
        self.center.valueChanged.connect(self.from_center); self.width_input.valueChanged.connect(self.from_center)
        self.button(side,'Ustaw wokół obecnego dźwięku',self.calibrate)
        self.label(side,'Odtwórz typowy fragment w komfortowej głośności. Przycisk przesunie pas bez zmiany jego szerokości.')
        side.addStretch()
        self.add_settings()
        self.sync()
        self.resize(self.shared.settings()['window_w'],self.shared.settings()['window_h'])
        self.timer=QTimer(self); self.timer.timeout.connect(self.refresh); self.timer.start(50)
        self.worker.start()
        self.saver.start(300)

    def card(self):
        f=QFrame(); f.setObjectName('card'); l=QVBoxLayout(f); l.setContentsMargins(16,14,16,14); return f,l

    def label(self,layout,text,heading=False):
        w=QLabel(text); w.setWordWrap(True)
        w.setStyleSheet('font-weight:600;font-size:17px;' if heading else 'color:#475b78;')
        layout.addWidget(w); return w

    def button(self,layout,text,fn):
        b=QPushButton(text); b.clicked.connect(fn); layout.addWidget(b); return b

    def spin(self,lo,hi,unit):
        s=QDoubleSpinBox(); s.setRange(lo,hi); s.setDecimals(2); s.setSingleStep(.1 if unit.strip()=='s' else 1)
        s.setSuffix(unit); s.setKeyboardTracking(False); return s

    def field(self,layout,key,name,unit,desc):
        _,lo,hi=NUMERIC[key]; w=self.spin(lo,hi,unit); self.inputs[key]=w
        label=self.label(layout,name); label.setBuddy(w); w.setAccessibleName(name); w.setToolTip(desc)
        layout.addWidget(w); self.label(layout,desc)
        w.valueChanged.connect(lambda v,k=key:self.change({k:v}))

    def check(self,layout,text,key):
        w=QCheckBox(text); self.inputs[key]=w; layout.addWidget(w)
        w.toggled.connect(lambda v:self.change({key:v})); return w

    def add_settings(self):
        scroll=QScrollArea(); scroll.setWidgetResizable(True); panel=QWidget(); l=QVBoxLayout(panel)
        scroll.setWidget(panel); self.tabs.addTab(scroll,'Ustawienia')
        self.label(l,'Codzienne ustawienia',True)
        self.check(l,'Przywracaj poziom głośności po wyłączeniu regulacji lub zamknięciu', 'restore')
        self.check(l,'Dopasuj skalę miernika do zielonego pasa','auto_scale')
        self.check(l,'Pozwalaj aplikacji podgłaśniać (odznacz, aby tylko ściszała)','allow_raise')
        self.label(l,'Test chwilowo ścisza Windows i przywraca poziom po sekundzie. Nie włącza automatycznej regulacji.')
        self.test=self.button(l,'Przetestuj sterowanie Windows',lambda:self.worker.command('test'))
        self.button(l,'Zatrzymaj i przywróć poziom początkowy',lambda:self.worker.command('restore'))
        self.button(l,'Otwórz folder z config.json',lambda:os.startfile(str(BASE)))
        self.button(l,'Przywróć domyślne ustawienia',self.reset)
        self.label(l,'Zaawansowane · kliknij grupę, aby ją rozwinąć',True)
        for title,fields in GROUPS.items():
            toggle=QPushButton('Rozwiń: '+title); toggle.setCheckable(True); l.addWidget(toggle)
            frame,layout=self.card(); l.addWidget(frame); frame.hide()
            toggle.toggled.connect(frame.setVisible)
            toggle.toggled.connect(lambda on,b=toggle,t=title:b.setText(('Zwiń: ' if on else 'Rozwiń: ')+t))
            for f in fields: self.field(layout,*f)
        toggle=QPushButton('Rozwiń: Tor pomiaru'); toggle.setCheckable(True); l.addWidget(toggle)
        frame,layout=self.card(); l.addWidget(frame); frame.hide(); toggle.toggled.connect(frame.setVisible)
        self.tap=QComboBox(); self.tap.addItem('Przed głośnością Windows — wynik szacowany','pre'); self.tap.addItem('Po głośności Windows — wynik z pomiaru','post')
        layout.addWidget(self.tap); self.tap.currentIndexChanged.connect(lambda:self.change({'tap':self.tap.currentData()}))
        self.label(layout,'Przy wyłączonej regulacji odtwórz stały dźwięk i ścisz Windows. Jeśli surowe LUFS-S spada, wybierz „Po głośności Windows”. Jeśli się nie zmienia, wybierz „Przed”.')
        l.addStretch()

    def reset(self):
        if QMessageBox.question(self,'Reset ustawień','Przywrócić wartości fabryczne?')==QMessageBox.StandardButton.Yes:
            self.change(dict(DEFAULT))

    def set_range(self,a,b): self.change({'lower':a,'upper':b})

    def apply_preset(self):
        pair=PRESETS[self.presets.currentText()]
        if pair: self.set_range(*pair)
        self.presets.setCurrentText('Własny')

    def center_range(self,mid,width):
        width=max(3,min(109,width)); a=max(-110,min(-1-width,mid-width/2)); self.set_range(a,a+width)

    def from_center(self):
        if not self.syncing: self.center_range(self.center.value(),self.width_input.value())

    def calibrate(self):
        d=self.shared.snapshot()[0]; c=self.shared.settings()
        if not d['fresh'] or d['muted'] or d['rms']<=c['real'] or not -110 <= d['mean'] <= -1:
            QMessageBox.information(self,'Brak stabilnego sygnału','Odtwórz typowy fragment przez kilka sekund i spróbuj ponownie.'); return
        self.center_range(d['mean'],c['upper']-c['lower'])

    def change(self,values):
        if self.syncing: return
        c=self.shared.settings()
        if set(values)=={'lower'}: values['lower']=min(values['lower'],c['upper']-3)
        if set(values)=={'upper'}: values['upper']=max(values['upper'],c['lower']+3)
        if set(values)=={'minimum'}: values['minimum']=min(values['minimum'],c['maximum'])
        if set(values)=={'maximum'}: values['maximum']=max(values['maximum'],c['minimum'])
        if set(values)=={'silence'}: values['silence']=min(values['silence'],c['real']-3)
        if set(values)=={'real'}: values['real']=max(values['real'],c['silence']+3)
        self.shared.configure(values); self.sync(); self.saver.start(350)

    def sync(self):
        c=self.shared.settings(); self.syncing=True
        try:
            for k,w in self.inputs.items():
                if isinstance(w,QCheckBox): w.setChecked(c[k])
                else: w.setValue(c[k])
            self.center.setValue((c['lower']+c['upper'])/2); self.width_input.setValue(c['upper']-c['lower'])
            self.tap.setCurrentIndex(self.tap.findData(c['tap']))
            for k in ('center','span'): self.inputs[k].setEnabled(not c['auto_scale'])
            self.plot.c=c; self.plot.update()
        finally: self.syncing=False

    def save(self):
        if self.isMaximized(): size=self.normalGeometry().size()
        else: size=self.size()
        try:
            data={**self.shared.settings(),'window_w':size.width(),'window_h':size.height()}
            tmp=CONFIG.with_suffix('.tmp'); tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8'); os.replace(tmp,CONFIG)
            self.save_error=''
        except OSError as e:
            LOG.exception('Zapis config.json'); self.save_error=f' · Błąd zapisu ustawień: {e}'

    def refresh(self):
        with self.shared.lock: d=dict(self.shared.data)
        c=self.shared.settings(); self.plot.tick(d,c)
        active=d['fresh'] and not d['muted'] and d['rms']>c['silence']
        self.readout.setText(f"{self.plot.value:.1f} LUFS" if active and self.plot.value is not None else '— LUFS')
        self.status.setText(f"{d['status']}  ·  Windows {d['volume']:.0%}  ·  {d['reason']}"+getattr(self,'save_error',''))
        mode='Szacunek po głośności Windows' if c['tap']=='pre' else 'Pomiar po głośności Windows'
        raw=f"LUFS-S {d['short']:.1f}  ·  RMS {d['rms']:.1f} dBFS  ·  Szczyt {d['peak']:.1f} dBFS" if d['fresh'] else 'Brak świeżego pomiaru wejścia'
        self.metrics.setText(f"{mode}\n{raw}\n{d['device']}")
        self.power.setEnabled(d['enabled'] or (d['ready'] and d['fresh'])); self.power.setText('Wyłącz regulację' if d['enabled'] else 'Włącz regulację')
        self.mute.setEnabled(d['ready']); self.mute.setText('Odcisz' if d['muted'] else 'Wycisz')
        self.test.setEnabled(d['ready'] and not d['enabled']); self.tap.setEnabled(not d['enabled'])

    def closeEvent(self,event):
        self.quit_app(); event.accept()

    def quit_app(self):
        if self.quitting: return
        self.quitting=True; self.saver.stop(); self.save(); self.timer.stop()
        self.worker.stopevent.set(); self.worker.join(timeout=5)
        QApplication.instance().quit()

def main():
    if sys.platform!='win32':raise SystemExit('Wymagany Windows 10/11 x64.')
    import ctypes
    from ctypes import wintypes
    ctypes.windll.kernel32.CreateMutexW.argtypes=[ctypes.c_void_p,wintypes.BOOL,wintypes.LPCWSTR]
    ctypes.windll.kernel32.CreateMutexW.restype=wintypes.HANDLE
    ctypes.windll.kernel32.CloseHandle.argtypes=[wintypes.HANDLE]
    ctypes.windll.kernel32.CloseHandle.restype=wintypes.BOOL
    mutex=ctypes.windll.kernel32.CreateMutexW(None,False,'Local\\AudioLevelKeeper4')
    if ctypes.windll.kernel32.GetLastError()==183:
        ctypes.windll.user32.MessageBoxW(None,'AudioKeeper lub poprzednia wersja jest już uruchomiona.','Audio Level Keeper',0)
        if mutex:ctypes.windll.kernel32.CloseHandle(mutex)
        return 0
    app=QApplication(sys.argv);app.setQuitOnLastWindowClosed(False)
    window=Window();app.aboutToQuit.connect(window.quit_app);window.show()
    try:return app.exec()
    finally:
        if mutex:ctypes.windll.kernel32.CloseHandle(mutex)

if __name__=='__main__':sys.exit(main())
