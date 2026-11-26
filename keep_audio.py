"""Audio Level Keeper 4 — Windows 10/11, Python 3.11/3.12 x64."""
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
    QSplitter)

BASE = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'AudioLevelKeeper'
BASE.mkdir(parents=True, exist_ok=True)
CONFIG = BASE / 'config.json'
LOG = logging.getLogger('ALK4')
LOG.setLevel(logging.INFO)
fh = RotatingFileHandler(BASE/'app_v4.log', maxBytes=2000000, backupCount=3, encoding='utf-8')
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
NUMERIC.update(edge_start=(.8,.5,1),edge_step=(50.,0.,100.),visual_hold=(.6,0.,5.),fall_speed=(9.,1.,60.),deadband=(.6,0.,5.), window_w=(1150,810,4000),window_h=(780,610,2500))
DEFAULT = {key: limits[0] for key, limits in NUMERIC.items()}
DEFAULT.update(tap='pre', restore=True, allow_raise=True)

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
    result['allow_raise']=values.get('allow_raise',True) is True
    return result

def load():
    try:
        data=json.loads((CONFIG if CONFIG.exists() else BASE/'settings_v4.json').read_text(encoding='utf-8'))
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
        pos=2*position-1
        fraction=1. if abs(pos)>1 else c['edge_step']/100 if abs(pos)>=c['edge_start'] else 0.
        gain=(-1 if pos>0 else 1)*max(.65,2*(1-1/c['ratio'])) if fraction and c['ratio']>1 else 0.
        peak_over=m['peak']+attenuation-c['peak']
        if peak_over>0:
            gain=min(gain,-max(.65,peak_over)); fraction=1.
        step=c['step']*fraction/100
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
        if direction>0 and not c['allow_raise']: return result('Tryb tylko ściszania')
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
            target=max(volume,min(c['maximum']/100.,volume+step))
        else:
            target=min(volume,max(c['minimum']/100.,volume-step))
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


from PyQt6.QtCore import QPropertyAnimation, QEasingCurve, QByteArray
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (QStackedWidget, QGraphicsOpacityEffect, QMessageBox,
    QSizePolicy, QAbstractSpinBox)

THEME = """
QWidget {background:#101115;color:#f2edf5;font:14px 'Segoe UI';}
QFrame#pane {background:#191a21;border:1px solid #34333e;border-radius:16px;}
QLabel,QCheckBox {background:transparent;}
QPushButton,QDoubleSpinBox,QComboBox {background:#24232d;border:1px solid #454354;border-radius:8px;padding:7px 11px;}
QPushButton:hover {background:#39354b;}
QPushButton:focus,QDoubleSpinBox:focus,QComboBox:focus {border-color:#c6a7ff;}
QPushButton:checked {background:#3f325a;border-color:#9675ca;}
QPushButton:disabled {color:#a19cab;background:#222128;}
QScrollArea {border:0;background:#101115;}
QComboBox QAbstractItemView {background:#24232d;selection-background-color:#56446f;}
QPushButton#step {font-size:17px;font-weight:bold;padding:3px;}
"""
LOGO='''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><path d="M18 28v40m20-53v66m20-53v40m20-52v64" fill="none" stroke="#c6a7ff" stroke-width="10" stroke-linecap="round"/><circle cx="58" cy="48" r="8" fill="#ffc983"/></svg>'''

def icon_pixmap(size):
    pix=QPixmap(size,size); pix.fill(Qt.GlobalColor.transparent)
    painter=QPainter(pix); QSvgRenderer(QByteArray(LOGO.encode())).render(painter); painter.end()
    return pix

class Scope(QWidget):
    adjust=pyqtSignal(dict)
    def __init__(self):
        super().__init__(); self.setMinimumHeight(260); self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.c=dict(DEFAULT); self.value=None; self.target=None; self.quiet=None; self.drag=None
        self.last=time.monotonic(); self.setAccessibleName('Wykres poziomu dźwięku')
    def box(self): return QRectF(58,22,max(1,self.width()-79),max(1,self.height()-51))
    def y(self,v):
        r=self.box(); return r.center().y()-(v-self.c['center'])*r.height()/self.c['span']
    def fit(self):
        c=self.c; self.adjust.emit(dict(center=(c['lower']+c['upper'])/2,span=c['upper']-c['lower']+10))
    def zoom(self,f,at=.5):
        c=self.c; span=max(8,min(120,c['span']*f)); self.adjust.emit(dict(span=span,center=c['center']+(.5-at)*(c['span']-span)))
    def tick(self,c,level):
        self.c=c; now=time.monotonic(); dt=min(.25,now-self.last); self.last=now
        if level is not None:
            self.quiet=None
            if self.target is None or abs(level-self.target)>=c['deadband']: self.target=level
            if self.value is None: self.value=self.target
            tau=c['smooth']*(1 if self.target>=self.value else 1.5)
            self.value+=(self.target-self.value)*(-math.expm1(-dt/tau))
        else:
            self.target=None
            if self.quiet is None: self.quiet=now
            if self.value is not None and now-self.quiet>=c['visual_hold']:
                floor=c['center']-c['span']/2
                self.value=min(self.value,max(floor,self.value-c['fall_speed']*dt))
        self.update()
    def paintEvent(self,e):
        p=QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(),QColor('#191a21')); r=self.box()
        p.fillRect(r,QColor('#121218')); c=self.c
        def line(y,color,width=1):
            p.setPen(QPen(QColor(color),width)); p.drawLine(QPointF(r.left(),y),QPointF(r.right(),y))
        p.save(); p.setClipRect(r)
        p.fillRect(QRectF(r.left(),self.y(c['upper']),r.width(),self.y(c['lower'])-self.y(c['upper'])),QColor('#312641'))
        p.restore()
        stride=5 if c['span']<=45 else 10
        for n in range(math.ceil((c['center']-c['span']/2)/stride)*stride,math.floor(c['center']+c['span']/2)+1,stride):
            y=self.y(n); line(y,'#33303d'); p.setPen(QColor('#bdb4c9')); p.drawText(QRectF(0,y-10,47,20),Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter,str(n))
        for key,title in [('upper','Górna granica'),('lower','Dolna granica')]:
            actual=self.y(c[key]); y=max(r.top()+2,min(r.bottom()-2,actual)); line(y,'#c6a7ff',2)
            p.drawText(QPointF(r.left()+9,max(r.top()+15,y-5)),title+(' · poza widokiem' if y!=actual else ''))
        if self.value is not None:
            y=max(r.top()+3,min(r.bottom()-3,self.y(self.value))); line(y,'#ffc983',3)
            p.setBrush(QColor('#ffc983')); p.drawEllipse(QPointF(r.center().x(),y),6,6)
        p.setPen(QColor('#c3b9ce')); p.drawText(QPointF(r.left(),r.bottom()+21),'Punkty dźwięku · skala pionowa'); p.end()
    def wheelEvent(self,e):
        if not self.box().contains(e.position()) or not e.angleDelta().y(): e.ignore(); return
        self.zoom(1.15**(-e.angleDelta().y()/120),(e.position().y()-self.box().top())/self.box().height()); e.accept()
    def mousePressEvent(self,e):
        if not self.box().contains(e.position()): return
        btn=e.button(); y=e.position().y(); c=self.c
        if btn==Qt.MouseButton.RightButton: mode='axis'
        elif btn==Qt.MouseButton.LeftButton:
            edge=min(('lower','upper'),key=lambda k:abs(y-self.y(c[k])))
            mode=edge if abs(y-self.y(c[edge]))<9 else 'band' if self.y(c['upper'])<=y<=self.y(c['lower']) else 'axis'
        else: return
        self.drag=(mode,y,c.copy()); self.setCursor(Qt.CursorShape.ClosedHandCursor)
    def mouseMoveEvent(self,e):
        if self.drag is None: return
        mode,y,c=self.drag; d=(y-e.position().y())*c['span']/self.box().height(); a,b=c['lower'],c['upper']
        if mode=='axis': self.adjust.emit(dict(center=c['center']-d))
        elif mode=='band':
            d=max(-110-a,min(-1-b,d)); self.adjust.emit(dict(lower=round(a+d,2),upper=round(b+d,2)))
        elif mode=='lower': self.adjust.emit(dict(lower=round(max(-110,min(b-3,a+d)),2)))
        else: self.adjust.emit(dict(upper=round(min(-1,max(a+3,b+d)),2)))
    def mouseReleaseEvent(self,e): self.drag=None; self.unsetCursor()

GROUPS={
 'Reakcja przy granicach': [('edge_start','Jak blisko granicy zacząć','', '0,80 oznacza reakcję już przy −0,80 lub +0,80.'),('edge_step','Część zwykłego skoku',' %','50% ze skoku 4 pkt proc. daje 2 pkt proc. Ustaw 0%, aby korygować dopiero poza pasem.')],
 'Przerwy i cisza': [('silence','Kiedy uznać, że jest cicho',' dBFS','Poniżej tego poziomu aplikacja nie zmienia głośności.'),('real','Jak wyraźny ma być powrót dźwięku',' dBFS','Cichszy sygnał nie spowoduje podgłośnienia.'),('hold','Ile poczekać po ciszy',' s','Zapobiega reakcjom na pojedyncze krótkie dźwięki.')],
 'Tempo działania': [('average','Jak długo uśredniać dźwięk',' s','Dłużej oznacza mniej reakcji na krótkie zmiany.'),('down','Odstęp między ściszeniami',' s','Minimalny czas przed następnym ściszeniem.'),('up','Odstęp między podgłośnieniami',' s','Minimalny czas przed kolejnym podgłośnieniem.'),('reverse','Pauza przed zmianą kierunku',' s','Ogranicza naprzemienne podgłaśnianie i ściszanie.'),('attack','Opóźnienie reakcji na wzrost',' s','Większa wartość łagodzi reakcję.'),('release','Opóźnienie reakcji na spadek',' s','Większa wartość łagodzi reakcję.'),('peak','Kiedy reagować na nagły skok',' dBFS','Wykryty skok może wywołać pełne ściszenie. Nie jest to limiter.')],
 'Płynność wykresu': [('smooth','Wygładzanie linii',' s','Zmienia tylko sposób rysowania.'),('deadband','Pomijaj małe wahania',' pkt','Nie przesuwaj linii dla zmian mniejszych od tej wartości.'),('visual_hold','Zatrzymanie linii po zaniku',' s','Przez ten czas linia nie opada.'),('fall_speed','Tempo opadania przy ciszy',' pkt/s','Mniejsza liczba daje wolniejsze opadanie.')]
}

class Window(QMainWindow):
    def __init__(self):
        super().__init__(); self.shared=Shared(load()); self.worker=Worker(self.shared); self.fields={}; self.toggles={}; self.syncing=False; self.quitting=False; self.pending=0.; self.save_note=''
        c=self.shared.settings(); self.resize(int(c['window_w']),int(c['window_h'])); self.setMinimumSize(810,610)
        self.setWindowTitle('Keep Audio'); self.setWindowIcon(QIcon(icon_pixmap(96)))
        root=QWidget(); self.setCentralWidget(root); body=QHBoxLayout(root); body.setContentsMargins(16,16,16,16); body.setSpacing(14)
        rail,nav=self.card(); rail.setFixedWidth(146); body.addWidget(rail)
        badge=QLabel(); badge.setPixmap(icon_pixmap(47)); nav.addWidget(badge); self.label(nav,'KEEP AUDIO',18); nav.addSpacing(15)
        self.nav=[self.button(nav,'Pulpit',lambda:self.page(0)),self.button(nav,'Ustawienia',lambda:self.page(1))]
        for btn in self.nav: btn.setCheckable(True)
        nav.addStretch(); self.label(nav,'DŹWIĘK WINDOWS',11)
        self.stack=QStackedWidget(); body.addWidget(self.stack,1)
        self.build_dashboard(); self.build_settings(); self.page(0,False)
        self.saver=QTimer(self); self.saver.setSingleShot(True); self.saver.timeout.connect(self.save)
        self.sync(); self.worker.start(); self.timer=QTimer(self); self.timer.timeout.connect(self.refresh); self.timer.start(45); self.saver.start(400)
    def card(self):
        w=QFrame(); w.setObjectName('pane'); l=QVBoxLayout(w); l.setContentsMargins(15,13,15,13); return w,l
    def label(self,l,text,size=13):
        a=QLabel(text); a.setWordWrap(True); a.setStyleSheet(f'font-size:{size}px;color:'+('#f2edf5;font-weight:700;' if size>=16 else '#c8becf;')); l.addWidget(a); return a
    def button(self,l,text,action):
        b=QPushButton(text); b.clicked.connect(action); l.addWidget(b); return b
    def scroll(self):
        a=QScrollArea(); a.setWidgetResizable(True); w=QWidget(); a.setWidget(w); l=QVBoxLayout(w); l.setContentsMargins(0,0,5,0); return a,l
    def page(self,i,animate=True):
        self.stack.setCurrentIndex(i)
        for j,b in enumerate(self.nav): b.setChecked(i==j)
        if animate: self.fade(self.stack.widget(i))
    def fade(self,w):
        old=getattr(w,'animation',None)
        if old: old.stop(); old.deleteLater()
        effect=QGraphicsOpacityEffect(w); w.setGraphicsEffect(effect); anim=QPropertyAnimation(effect,b'opacity',w); w.animation=anim
        anim.setDuration(170); anim.setStartValue(.65); anim.setEndValue(1.); anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        def finish(): w.setGraphicsEffect(None); w.animation=None; anim.deleteLater()
        anim.finished.connect(finish); anim.start()
    def build_dashboard(self):
        scroll,l=self.scroll(); self.stack.addWidget(scroll)
        top,t=self.card(); l.addWidget(top); row=QHBoxLayout(); t.addLayout(row)
        headline=QVBoxLayout(); row.addLayout(headline,1); self.label(headline,'Dźwięk na żywo',25); self.state=self.label(headline,'Łączenie z Windows Audio…')
        self.mute=self.button(row,'Wycisz',lambda:self.worker.command('mute')); self.power=self.button(row,'Włącz',self.toggle)
        meter,m=self.card(); l.addWidget(meter,1); meter.setMinimumHeight(380)
        bar=QHBoxLayout(); m.addLayout(bar); self.reading=self.label(bar,'— pkt',23); bar.addStretch()
        self.button(bar,'− Widok',lambda:self.scope.zoom(1.22)); self.button(bar,'+ Widok',lambda:self.scope.zoom(1/1.22)); self.button(bar,'Dopasuj pas',lambda:self.scope.fit())
        self.scope=Scope(); self.scope.adjust.connect(self.change); m.addWidget(self.scope,1)
        self.position=self.label(m,'Pozycja w paśmie: —'); self.label(m,'Rolka: zbliżenie · przeciągnij poza pasem lub prawym przyciskiem: przesuń skalę · przeciągnij pas: przesuń obie granice.')
        columns=QHBoxLayout(); l.addLayout(columns); left,a=self.card(); right,b=self.card(); columns.addWidget(left,1); columns.addWidget(right,2)
        self.volume=self.label(a,'Głośność Windows · —',17)
        self.field(a,'minimum','Najniżej',' %'); self.field(a,'maximum','Najwyżej',' %'); self.field(a,'step','Skok suwaka',' pkt proc.')
        self.label(a,'Limity dotyczą regulacji automatycznej, nie ręcznej zmiany głośności.')
        self.label(b,'Jak głośno ma być?',17); self.label(b,'Fioletowy pas pokazuje wygodny zakres dźwięku. Punkty dźwięku nie są procentami suwaka Windows.')
        choice=QComboBox(); choice.addItems(['Ustaw dolną i górną granicę','Ustaw środek i szerokość']); b.addWidget(choice)
        self.range_pages=QStackedWidget(); b.addWidget(self.range_pages); choice.currentIndexChanged.connect(self.range_pages.setCurrentIndex)
        self.range_pages.currentChanged.connect(lambda i:self.fade(self.range_pages.widget(i)))
        one=QWidget(); two=QWidget(); self.range_pages.addWidget(one); self.range_pages.addWidget(two)
        x=QVBoxLayout(one); y=QVBoxLayout(two); x.setContentsMargins(0,0,0,0); y.setContentsMargins(0,0,0,0)
        self.field(x,'lower','Dolna granica · za cicho',' pkt'); self.field(x,'upper','Górna granica · za głośno',' pkt')
        self.mid=self.spinner(y,'Wygodny poziom',-108.5,-2.5,' pkt'); self.width=self.spinner(y,'Szerokość wygodnego przedziału',3,109,' pkt')
        self.mid.valueChanged.connect(self.from_center); self.width.valueChanged.connect(self.from_center)
        self.label(b,'Np. środek −35 i szerokość 10 pkt dają zakres od −40 do −30.')
        actions=QHBoxLayout(); b.addLayout(actions); preset=QComboBox(); preset.addItems(['Gotowe zakresy…','Ciszej: −58 do −48','Średnio: −45 do −35','Głośniej: −38 do −30']); actions.addWidget(preset)
        def apply(i):
            if i:
                a,z=[(-58,-48),(-45,-35),(-38,-30)][i-1]; self.change(dict(lower=a,upper=z,center=(a+z)/2,span=z-a+10)); preset.setCurrentIndex(0)
        preset.activated.connect(apply); self.button(actions,'Użyj obecnego poziomu',self.calibrate)
    def spinner(self,l,title,lo,hi,unit,step=1.):
        label=self.label(l,title); row=QHBoxLayout(); l.addLayout(row); w=QDoubleSpinBox(); w.setRange(lo,hi); w.setDecimals(2); w.setSuffix(unit); w.setSingleStep(step); w.setKeyboardTracking(False); w.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        label.setBuddy(w); w.setAccessibleName(title)
        a=self.button(row,'−',w.stepDown); row.addWidget(w,1); b=self.button(row,'+',w.stepUp)
        for btn,word in [(a,'Zmniejsz'),(b,'Zwiększ')]: btn.setObjectName('step'); btn.setFixedWidth(39); btn.setAutoRepeat(True); btn.setAccessibleName(word+' — '+title)
        return w
    def field(self,l,k,title,unit,desc=''):
        _,lo,hi=NUMERIC[k]; w=self.spinner(l,title,lo,hi,unit,.05 if k=='edge_start' else .1 if unit==' s' else 1); self.fields[k]=w
        w.valueChanged.connect(lambda v:self.change({k:v})); w.setToolTip(desc)
        if desc: self.label(l,desc)
    def accordion(self,l,title,subtitle):
        w,a=self.card(); l.addWidget(w); b=self.button(a,'▸  '+title,lambda:None); b.setCheckable(True); self.label(a,subtitle)
        contents=QWidget(); inner=QVBoxLayout(contents); inner.setContentsMargins(0,0,0,0); a.addWidget(contents); contents.hide()
        def toggle(on):
            b.setText(('▾  ' if on else '▸  ')+title); contents.setVisible(on)
            if on: self.fade(contents)
        b.toggled.connect(toggle); return inner
    def build_settings(self):
        sc,l=self.scroll(); self.stack.addWidget(sc); self.label(l,'Ustawienia',26); self.label(l,'Wybierz temat. Zmiany zapisują się automatycznie; nie musisz edytować żadnych plików.')
        a=self.accordion(l,'Zachowanie automatyki','Podgłaśnianie, przywracanie i test Windows.')
        for k,text in [('allow_raise','Pozwalaj podgłaśniać'),('restore','Przywróć głośność po wyłączeniu regulacji')]:
            w=QCheckBox(text); a.addWidget(w); self.toggles[k]=w; w.toggled.connect(lambda on,key=k:self.change({key:on}))
        self.test=self.button(a,'Przetestuj sterowanie Windows',lambda:self.worker.command('test')); self.button(a,'Zatrzymaj i przywróć głośność',lambda:self.worker.command('restore'))
        for title,fields in GROUPS.items():
            panel=self.accordion(l,title,fields[0][3]);
            for f in fields: self.field(panel,*f)
        panel=self.accordion(l,'Odczyt dźwięku i diagnostyka','Zmień sposób pomiaru tylko wtedy, gdy odczyt zachowuje się nieprawidłowo.')
        self.tap=QComboBox(); self.tap.addItem('Przed suwakiem Windows · szacuj wynik','pre'); self.tap.addItem('Po suwaku Windows · użyj pomiaru','post'); panel.addWidget(self.tap)
        self.label(panel,'Przy wyłączonej regulacji ścisz Windows podczas odtwarzania stałego sygnału. Jeśli odczyt LUFS-S spada, wybierz „Po suwaku”.')
        self.tap.currentIndexChanged.connect(lambda:self.change(dict(tap=self.tap.currentData()))); self.details=self.label(panel,'—')
        self.button(l,'Przywróć ustawienia domyślne',self.reset); l.addStretch()
    def toggle(self):
        self.pending=time.monotonic()+.35; self.power.setEnabled(False); self.worker.command('toggle')
    def from_center(self):
        if self.syncing: return
        width=self.width.value(); low=max(-110,min(-1-width,self.mid.value()-width/2)); self.change(dict(lower=low,upper=low+width))
    def calibrate(self):
        d=self.shared.snapshot()[0]; c=self.shared.settings(); m=d['mean']
        if not d['fresh'] or d['muted'] or d['rms']<c['real'] or not -110<=m<=-1:
            QMessageBox.information(self,'Brak odczytu','Odtwórz typowy fragment przy wygodnej głośności i spróbuj ponownie.'); return
        width=c['upper']-c['lower']; a=max(-110,min(-1-width,m-width/2)); self.change(dict(lower=a,upper=a+width)); self.scope.fit()
    def reset(self):
        if QMessageBox.question(self,'Reset','Przywrócić ustawienia domyślne?')==QMessageBox.StandardButton.Yes: self.change(dict(DEFAULT))
    def change(self,values):
        if self.syncing: return
        c=self.shared.settings()
        for key,other,gap,compare in [('lower','upper',-3,min),('upper','lower',3,max),('minimum','maximum',0,min),('maximum','minimum',0,max),('silence','real',-3,min),('real','silence',3,max)]:
            if set(values)=={key}: values[key]=compare(values[key],c[other]+gap)
        self.shared.configure(values); self.sync(); self.saver.start(400)
    def sync(self):
        c=self.shared.settings(); self.syncing=True
        try:
            for k,w in self.fields.items(): w.setValue(c[k])
            for k,w in self.toggles.items(): w.setChecked(c[k])
            self.tap.setCurrentIndex(self.tap.findData(c['tap'])); self.mid.setValue((c['lower']+c['upper'])/2); self.width.setValue(c['upper']-c['lower']); self.scope.c=c; self.scope.update()
        finally: self.syncing=False
    def refresh(self):
        with self.shared.lock: d=dict(self.shared.data)
        c=self.shared.settings(); ok=d['ready'] and d['fresh'] and not d['muted'] and d['rms']>c['silence']; self.scope.tick(c,d['output'] if ok else None)
        self.reading.setText(f'{self.scope.value:.1f} pkt' if ok and self.scope.value is not None else '— pkt')
        pos=2*(d['mean']-c['lower'])/(c['upper']-c['lower'])-1
        self.position.setText(f'Pozycja w paśmie: {pos:+.2f}   ·   −1 dół / 0 środek / +1 góra' if ok else 'Pozycja w paśmie: —')
        self.volume.setText(f"Głośność Windows · {d['volume']:.0%}" if d['ready'] else 'Głośność Windows · —')
        color='#e8798d' if d['enabled'] else '#73dcb3'
        if getattr(self,'power_color',None)!=color:
            self.power_color=color; self.power.setStyleSheet(f'QPushButton{{background:{color};color:#16131b;font-weight:bold;}} QPushButton:disabled{{background:#292632;color:#b2aabb;}}')
        self.power.setEnabled((d['ready'] or d['enabled']) and time.monotonic()>=self.pending); self.power.setText('Wyłącz' if d['enabled'] else 'Włącz')
        self.mute.setText('Odcisz' if d['muted'] else 'Wycisz'); self.mute.setEnabled(d['ready']); self.test.setEnabled(d['ready'] and not d['enabled']); self.tap.setEnabled(not d['enabled'])
        self.state.setText(f"{d['status']} · {d['reason']}"+self.save_note); self.details.setText(f"{d['device']}\nLUFS-S {d['short']:.1f} · RMS {d['rms']:.1f} dBFS · szczyt {d['peak']:.1f} dBFS" if d['fresh'] else 'Brak świeżego pomiaru')
    def save(self):
        size=self.normalGeometry().size() if self.isMaximized() else self.size()
        try:
            tmp=CONFIG.with_suffix('.keep.tmp'); tmp.write_text(json.dumps(dict(self.shared.settings(),window_w=size.width(),window_h=size.height()),indent=2,ensure_ascii=False),encoding='utf-8'); os.replace(tmp,CONFIG); self.save_note=''
        except OSError: LOG.exception('Zapis ustawień'); self.save_note=' · Nie zapisano ustawień'
    def closeEvent(self,e): self.quit_app(); e.accept()
    def quit_app(self):
        if self.quitting: return
        self.quitting=True; self.saver.stop(); self.timer.stop(); self.save(); self.worker.stop_event.set(); self.worker.join(timeout=5); QApplication.instance().quit()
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
        ctypes.windll.user32.MessageBoxW(None,'Zamknij wcześniej uruchomioną wersję AudioKeepera.','Audio Level Keeper',0)
        if mutex:ctypes.windll.kernel32.CloseHandle(mutex)
        return 0
    app=QApplication(sys.argv);app.setQuitOnLastWindowClosed(False); app.setStyle('Fusion'); app.setStyleSheet(THEME)
    window=Window();app.aboutToQuit.connect(window.quit_app);window.show()
    try:return app.exec()
    finally:
        if mutex:ctypes.windll.kernel32.CloseHandle(mutex)

if __name__=='__main__':sys.exit(main())
