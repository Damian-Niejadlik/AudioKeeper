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
CONFIG = BASE / 'settings_v4.json'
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
DEFAULT = {key: limits[0] for key, limits in NUMERIC.items()}
DEFAULT.update(tap='pre', restore=True)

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
    return result

def load():
    try:
        data=json.loads(CONFIG.read_text(encoding='utf-8'))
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

class Plot(QWidget):
    rangeChanged=pyqtSignal(float,float)
    viewChanged=pyqtSignal(dict)
    def __init__(self,shared):
        super().__init__()
        self.shared=shared
        self.drag=None
        self.hover=None
        self.setMouseTracking(True)
        self.setMinimumSize(380,260)
        self.setToolTip('Linia: przesuń granicę. Pas: przesuń obie granice.\nŚrodkowy przycisk: przesuń widok. Kółko: zoom Y. Ctrl+kółko: zoom czasu.')
    def box(self): return QRectF(60,30,max(10,self.width()-80),max(10,self.height()-76))
    def y(self,v):
        c=self.shared.settings(); r=self.box()
        return r.center().y()-(v-c['center'])/c['span']*r.height()
    def value(self,y):
        c=self.shared.settings(); r=self.box()
        return c['center']+(r.center().y()-y)/r.height()*c['span']
    def smooth(self):
        _,hist=self.shared.snapshot()
        window=self.shared.settings()['smooth']
        buf=deque(); total=weighted=0.; prev=None; result=[]
        for stamp,fast,mean in hist:
            gap=.1 if prev is None else stamp-prev
            if gap>.5: buf.clear();total=weighted=0.
            dt=max(.001,min(.25,gap));prev=stamp
            energy=10.**(max(-150.,min(20.,fast))/10.)
            buf.append([dt,energy]);total+=dt;weighted+=dt*energy
            while total>window and buf:
                used=min(total-window,buf[0][0])
                total-=used;weighted-=used*buf[0][1];buf[0][0]-=used
                if buf[0][0]<=1e-9:buf.popleft()
            value=10.*math.log10(max(weighted/max(total,1e-9),1e-15))
            result.append((stamp,value,mean))
        return result
    def fit(self):
        c=self.shared.settings();now=time.monotonic()
        values=[v for t,v,_ in self.smooth() if now-t<c['seconds'] and -130<v<20]
        if not values:return
        lo,hi=np.percentile(values,[2,98])
        self.viewChanged.emit(dict(center=float((lo+hi)/2),span=max(8.,min(120.,float(hi-lo+8)))))
    def zoom(self,factor,anchor_y=None):
        c=self.shared.settings();r=self.box()
        anchor=self.value(r.center().y() if anchor_y is None else anchor_y)
        span=max(8.,min(120.,c['span']*factor))
        center=anchor+(c['center']-anchor)*span/c['span']
        self.viewChanged.emit(dict(span=span,center=center))
    def wheelEvent(self,e):
        if not self.box().contains(e.position()):e.ignore();return
        delta=e.angleDelta().y()
        if not delta:return
        f=.8 if delta>0 else 1.25
        if e.modifiers()&Qt.KeyboardModifier.ControlModifier:
            self.viewChanged.emit(dict(seconds=max(5.,min(60.,self.shared.settings()['seconds']*f))))
        else:self.zoom(f,e.position().y())
        e.accept()
    def handles(self):
        c=self.shared.settings();r=self.box()
        a=max(r.top()+14,min(r.bottom()-14,self.y(c['upper'])))
        b=max(r.top()+14,min(r.bottom()-14,self.y(c['lower'])))
        if b-a<34:a=max(r.top()+14,min(a,r.bottom()-48));b=a+34
        return {'upper':a,'lower':b}
    def hit(self,pos):
        if not self.box().contains(pos):return None
        h=self.handles();key=min(h,key=lambda k:abs(pos.y()-h[k]))
        if abs(pos.y()-h[key])<13:return key
        c=self.shared.settings()
        if self.y(c['upper'])<pos.y()<self.y(c['lower']):return 'range'
        return None
    def mousePressEvent(self,e):
        if not self.box().contains(e.position()):return
        if e.button()==Qt.MouseButton.MiddleButton:self.drag='view'
        elif e.button()==Qt.MouseButton.LeftButton:self.drag=self.hit(e.position())
        else:return
        if self.drag:
            self.start=QPointF(e.position());self.initial=self.shared.settings()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
    def mouseMoveEvent(self,e):
        if not self.drag:
            self.hover=self.hit(e.position())
            self.setCursor(Qt.CursorShape.SizeVerCursor if self.hover in ('lower','upper') else Qt.CursorShape.OpenHandCursor if self.hover=='range' else Qt.CursorShape.ArrowCursor)
            return
        c=self.initial
        delta=-(e.position().y()-self.start.y())/self.box().height()*c['span']
        if self.drag=='view':self.viewChanged.emit(dict(center=c['center']-delta));return
        low,high=c['lower'],c['upper']
        if self.drag=='range':
            delta=max(-110.-low,min(-1.-high,delta));low+=delta;high+=delta
        elif self.drag=='upper':high=max(low+3.,min(-1.,high+delta))
        else:low=max(-110.,min(high-3.,low+delta))
        self.rangeChanged.emit(round(low,1),round(high,1))
    def mouseReleaseEvent(self,e):self.drag=None;self.unsetCursor()
    def mouseDoubleClickEvent(self,e):
        if e.button()==Qt.MouseButton.LeftButton:self.fit()
    def paintEvent(self,e):
        c=self.shared.settings();hist=self.smooth();r=self.box();now=time.monotonic()
        p=QPainter(self);p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(),QColor('#090d13'))
        p.setPen(QColor('#879bb4'));p.drawText(10,18,'LUFS • stała skala')
        spacing=1 if c['span']<=12 else 2 if c['span']<=24 else 5 if c['span']<=60 else 10
        bottom=c['center']-c['span']/2
        for v in np.arange(math.ceil(bottom/spacing)*spacing,bottom+c['span']+.01,spacing):
            y=self.y(v);p.setPen(QPen(QColor('#233044'),1));p.drawLine(int(r.left()),int(y),int(r.right()),int(y))
            p.setPen(QColor('#9aaac1'));p.drawText(QRectF(0,y-10,50,20),Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter,f'{v:.0f}')
        for i in range(6):
            x=r.left()+i/5*r.width();p.setPen(QPen(QColor('#172130'),1));p.drawLine(int(x),int(r.top()),int(x),int(r.bottom()))
        p.save();p.setClipRect(r)
        p.fillRect(QRectF(r.left(),self.y(c['upper']),r.width(),self.y(c['lower'])-self.y(c['upper'])),QColor(60,165,250,24))
        for column,color,width in ((2,'#d8b373',1.8),(1,'#54ccff',3.5)):
            path=QPainterPath();previous=None
            for h in hist:
                if now-h[0]>c['seconds']:continue
                x=r.right()-(now-h[0])/c['seconds']*r.width();y=self.y(h[column])
                if previous is None or h[0]-previous>.5:path.moveTo(x,y)
                else:path.lineTo(x,y)
                previous=h[0]
            if column==1:p.setPen(QPen(QColor(60,190,255,24),10));p.drawPath(path)
            pen=QPen(QColor(color),width);pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin);pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen);p.drawPath(path)
        p.restore()
        for key,y in self.handles().items():
            color='#ff8498' if key=='upper' else '#90dbb4'
            off=abs(self.y(c[key])-y)>18
            p.setPen(QPen(QColor(color),1.7,Qt.PenStyle.DashLine if off else Qt.PenStyle.SolidLine))
            p.drawLine(int(r.left()),int(y),int(r.right()),int(y))
            text=('Górna' if key=='upper' else 'Dolna')+f" granica {c[key]:.1f} LUFS"+(' • poza skalą' if off else '')
            rect=QRectF(r.left()+8,y-13,min(r.width()-12,330),26)
            p.fillRect(rect,QColor('#142131'));p.drawText(rect.adjusted(8,0,0,0),Qt.AlignmentFlag.AlignVCenter,text)
        p.setPen(QColor('#8fa3be'));p.drawText(int(r.left()),self.height()-23,f"{c['seconds']:.0f} s temu")
        p.drawText(int(r.right()-35),self.height()-23,'teraz')
        p.drawText(int(r.left()),self.height()-6,'Pas: przesuń zakres • linia: jedna granica • środkowy: przesuń widok')
        p.end()

STYLE="""
QWidget {background:#0a0e14;color:#e5edf8;font-family:"Segoe UI";font-size:13px;}
QLabel {background:transparent;}
QFrame#card,QGroupBox {background:#111925;border:1px solid #27374c;border-radius:10px;}
QGroupBox {margin-top:12px;padding:15px 8px 8px;}
QGroupBox::title {subcontrol-origin:margin;left:12px;color:#b8d3ef;}
QPushButton {background:#1c2a3d;border:1px solid #334961;border-radius:7px;padding:9px 12px;}
QPushButton:hover {background:#283f5a;border-color:#56cdff;}
QPushButton:disabled {color:#566579;background:#111822;}
QPushButton#power {background:#56cdff;color:#071722;font-weight:600;}
QDoubleSpinBox,QComboBox {background:#0b121d;border:1px solid #344960;border-radius:5px;padding:5px;min-height:21px;}
QScrollArea {border:none;}
QSplitter::handle {background:#263449;width:5px;}
QToolTip {background:#24374e;color:white;border:1px solid #56cdff;}
"""

class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.shared=Shared(load());self.worker=Worker(self.shared)
        self.inputs={};self.quitting=False
        self.setWindowTitle('Audio Level Keeper 4');self.resize(1250,820);self.setMinimumSize(920,640)
        self.setStyleSheet(STYLE)
        self.save_timer=QTimer(self);self.save_timer.setSingleShot(True);self.save_timer.timeout.connect(self.save)
        body=QWidget();self.setCentralWidget(body);outer=QVBoxLayout(body);outer.setContentsMargins(18,16,18,16)
        heading=QLabel('AUDIO LEVEL KEEPER  /  04');heading.setStyleSheet('font-size:17px;color:#a9c6e8;font-weight:600;');outer.addWidget(heading)
        top=QHBoxLayout();self.volume=QLabel('Windows —%');self.volume.setStyleSheet('font-size:27px;color:#91ddb5;')
        self.power=QPushButton('WŁĄCZ regulację');self.power.setObjectName('power');self.power.clicked.connect(lambda:self.worker.command('toggle'))
        self.mute=QPushButton('Wycisz');self.mute.clicked.connect(lambda:self.worker.command('mute'))
        self.test=QPushButton('Test Windows −4');self.test.clicked.connect(lambda:self.worker.command('test'))
        top.addWidget(self.volume);top.addStretch();top.addWidget(self.test);top.addWidget(self.mute);top.addWidget(self.power);outer.addLayout(top)
        self.status=QLabel('Łączenie…');self.status.setStyleSheet('font-size:15px;color:#f1c77f;');outer.addWidget(self.status)
        self.reason=QLabel('');self.reason.setWordWrap(True);self.reason.setStyleSheet('color:#afc0d7;');outer.addWidget(self.reason)
        split=QSplitter(Qt.Orientation.Horizontal)
        left=QWidget();ll=QVBoxLayout(left);ll.setContentsMargins(0,0,8,0)
        self.plot=Plot(self.shared);self.plot.rangeChanged.connect(self.change_range);self.plot.viewChanged.connect(self.configure)
        toolbar=QHBoxLayout();toolbar.addWidget(QLabel('WIDOK WYKRESU'));toolbar.addStretch()
        for text,fn in [('Powiększ +',lambda:self.plot.zoom(.8)),('Pomniejsz −',lambda:self.plot.zoom(1.25)),('Dopasuj raz',self.plot.fit)]:
            b=QPushButton(text);b.clicked.connect(fn);toolbar.addWidget(b)
        ll.addLayout(toolbar);ll.addWidget(self.plot,1)
        legend=QLabel('NIEBIESKA: wygładzony widok • ZŁOTA: średnia sterująca\nKółko: zoom pionowy • Ctrl+kółko: szerokość czasu • dwuklik: dopasuj raz')
        legend.setWordWrap(True);legend.setStyleSheet('color:#8ea7c4;');ll.addWidget(legend)
        self.metrics=QLabel('');self.metrics.setWordWrap(True);ll.addWidget(self.metrics)
        split.addWidget(left)
        scroll=QScrollArea();scroll.setWidgetResizable(True);scroll.setMinimumWidth(300)
        panel=QWidget();self.panel=QVBoxLayout(panel);scroll.setWidget(panel);split.addWidget(scroll)
        split.setSizes([850,340]);split.setStretchFactor(0,1);split.setStretchFactor(1,0);outer.addWidget(split,1)
        self.group('1. Zakres i głośność',[
            ('lower','Dolna granica',' LUFS','Poniżej: podgłaśnianie przy potwierdzonym dźwięku.'),
            ('upper','Górna granica',' LUFS','Powyżej: tłumienie. Minimum 3 LUFS odstępu.'),
            ('minimum','Minimum Windows',' %','Nie wymusza podgłośnienia, gdy sam ustawisz niżej.'),
            ('maximum','Maksimum Windows',' %','Aplikacja nie podgłośni powyżej tego poziomu; nie blokuje innych programów.'),
            ('step','Krok Windows',' pkt','Domyślnie 4: np. 30 → 34. Końcowy krok przy limicie może być mniejszy.')])
        self.group('2. Cisza — najpierw sprawdź RMS',[
            ('silence','Próg ciszy',' dBFS','RMS poniżej progu natychmiast blokuje wszystkie zmiany. Próg odnosi się do wejścia loopback.'),
            ('real','Próg realnego dźwięku',' dBFS','RMS musi przekroczyć próg, aby rozpocząć HOLD i dopuścić podgłaśnianie. Szum też może przekroczyć próg.'),
            ('hold','HOLD po ciszy',' s','Czas bez zmiany po powrocie rzeczywistego sygnału.')])
        self.group('3. Stabilność i dynamika',[
            ('average','Średnia regulatora',' s','Średnia energii: większe okno daje spokojniejszą reakcję.'),
            ('ratio','Siła kompresji',' :1','1 wyłącza korektę zakresową; 3 jest ustawieniem umiarkowanym.'),
            ('anticipation','Strefa wyprzedzenia','','0,10: reakcja przy wewnętrznych 10% zakresu.'),
            ('attack','Attack',' s','Narastanie tłumienia; nie jest gwarancją zatrzymania pierwszego impulsu.'),
            ('release','Release',' s','Wygładzanie narastania korekty w stronę podgłaśniania.'),
            ('down','Odstęp przyciszania',' s','Minimalny odstęp między krokami w dół.'),
            ('up','Odstęp podgłaśniania',' s','Minimalny odstęp między krokami w górę.'),
            ('reverse','Blokada kierunku',' s','Czas przed odwróceniem kierunku regulacji.'),
            ('peak','Próg ochrony peak',' dBFS','Priorytet tłumienia wykrytych szczytów. Nie jest limiterem true-peak DSP.')])
        self.group('4. Wykres — niezależny od regulacji',[
            ('smooth','Wygładzanie niebieskiej',' s','Dodatkowa średnia energii dla widoku. Nie zmienia regulatora.'),
            ('span','Zakres pionowy',' LUFS','Mniej = silniejsze pionowe rozciągnięcie.'),
            ('center','Środek osi Y',' LUFS','Stały środek widoku. Program nie przesuwa go automatycznie.'),
            ('seconds','Historia',' s','Mniej sekund = silniejsze poziome rozciągnięcie.'),
            ('aspect','Proporcje szer./wys.',' :1','Około 2:1; ograniczone rozmiarem okna.')])
        self.panel.addWidget(QLabel('Miejsce pomiaru loopback:'))
        self.tap=QComboBox();self.tap.addItem('Przed master — poziom szacowany','pre');self.tap.addItem('Po master — poziom zmierzony','post')
        self.tap.setCurrentIndex(0 if self.shared.settings()['tap']=='pre' else 1)
        self.tap.currentIndexChanged.connect(lambda _:self.configure(dict(tap=self.tap.currentData())))
        self.panel.addWidget(self.tap)
        tip=QLabel('Test toru przy wyłączonej regulacji: zmniejsz Windows ręcznie i obserwuj wejściowe LUFS-S. Jeśli nie spada, wybierz „Przed master”. Jeśli spada, wybierz „Po master”.')
        tip.setWordWrap(True);tip.setStyleSheet('color:#a4b5ca;');self.panel.addWidget(tip)
        self.restore=QCheckBox('Przywróć głośność po WYŁĄCZ / wyjściu');self.restore.setChecked(self.shared.settings()['restore'])
        self.restore.toggled.connect(lambda v:self.configure(dict(restore=v)));self.panel.addWidget(self.restore)
        reset=QPushButton('Zatrzymaj i przywróć poziom początkowy');reset.clicked.connect(lambda:self.worker.command('restore'));self.panel.addWidget(reset)
        self.panel.addStretch()
        pix=QPixmap(64,64);pix.fill(QColor('#0a0e14'));p=QPainter(pix);p.setBrush(QColor('#56cdff'));p.drawRoundedRect(12,12,40,40,10,10);p.end()
        icon=QIcon(pix);self.setWindowIcon(icon);self.tray=QSystemTrayIcon(icon,self);menu=QMenu(self)
        for text,fn in [('Pokaż',self.showNormal),('Wycisz / odcisz',lambda:self.worker.command('mute')),('Zakończ',self.quit_app)]:
            action=QAction(text,self);action.triggered.connect(fn);menu.addAction(action)
        self.tray.setContextMenu(menu);self.tray.activated.connect(self.tray_click);self.tray.show()
        self.timer=QTimer(self);self.timer.timeout.connect(self.refresh);self.timer.start(100)
        self.worker.start()
    def group(self,title,definitions):
        box=QGroupBox(title);grid=QGridLayout(box)
        for row,(key,text,suffix,tip) in enumerate(definitions):
            _,lo,hi=NUMERIC[key];label=QLabel(text);label.setWordWrap(True);label.setToolTip(tip)
            spin=QDoubleSpinBox();spin.setRange(lo,hi);spin.setDecimals(2 if key in ('anticipation','attack','down','up','aspect') else 1)
            spin.setSingleStep(.1 if key in ('average','hold','attack','release','down','up','smooth','reverse') else .05 if key=='anticipation' else .25 if key=='aspect' else 1.)
            spin.setSuffix(suffix);spin.setValue(self.shared.settings()[key]);spin.setToolTip(tip)
            spin.valueChanged.connect(lambda v,k=key:self.configure({k:float(v)}))
            grid.addWidget(label,row,0);grid.addWidget(spin,row,1);self.inputs[key]=spin
        self.panel.addWidget(box)
    def configure(self,changes):
        c=self.shared.settings();c.update(changes)
        if 'lower' in changes and 'upper' not in changes:c['upper']=max(c['upper'],min(-1.,c['lower']+3.))
        if 'upper' in changes and 'lower' not in changes:c['lower']=min(c['lower'],c['upper']-3.)
        c=self.shared.configure(c)
        for key,spin in self.inputs.items():
            if abs(spin.value()-c[key])>.0001:
                spin.blockSignals(True);spin.setValue(c[key]);spin.blockSignals(False)
        self.save_timer.start(300);self.plot.update()
    def change_range(self,low,high):self.configure(dict(lower=low,upper=high))
    def save(self):
        try:
            temp=CONFIG.with_suffix('.tmp');temp.write_text(json.dumps(self.shared.settings(),ensure_ascii=False,indent=2),encoding='utf-8');os.replace(temp,CONFIG)
        except Exception:LOG.exception('Zapis ustawień');self.reason.setText('Błąd zapisu ustawień — sprawdź app_v4.log')
    def refresh(self):
        d,_=self.shared.snapshot();c=self.shared.settings()
        self.volume.setText(f"Windows {d['volume']*100:.0f}%"+(' • MUTE' if d['muted'] else ''))
        self.status.setText(d['status']);self.reason.setText(d['reason'])
        self.power.setEnabled(d['ready']);self.mute.setEnabled(d['ready']);self.test.setEnabled(d['ready'] and not d['enabled'])
        self.power.setText('WYŁĄCZ regulację' if d['enabled'] else 'WŁĄCZ regulację')
        self.mute.setText('Odcisz' if d['muted'] else 'Wycisz');self.tap.setEnabled(not d['enabled'])
        mode='SZACOWANY po master' if c['tap']=='pre' else 'ZMIERZONY po master'
        self.metrics.setText(f"Poziom {mode}: {d['output']:.1f} LUFS | średnia: {d['mean']:.1f} LUFS\nWEJŚCIE: RMS {d['rms']:.1f} dBFS • LUFS-S {d['short']:.1f} • peak {d['peak']:.1f} dBFS\nPozycja w zakresie: {d['position']*100:.0f}% • {'dane aktualne' if d['fresh'] else 'brak świeżych danych'}\n{d['device']}")
        desired=max(260,min(650,int(self.plot.width()/c['aspect'])))
        self.plot.setMaximumHeight(desired);self.plot.update()
    def tray_click(self,reason):
        if reason==QSystemTrayIcon.ActivationReason.DoubleClick:self.showNormal();self.raise_();self.activateWindow()
    def closeEvent(self,event):
        if self.quitting:event.accept()
        elif QSystemTrayIcon.isSystemTrayAvailable():event.ignore();self.hide()
        else:self.quit_app();event.accept()
    def quit_app(self):
        if self.quitting:return
        self.quitting=True;self.save();self.timer.stop();self.worker.stop_event.set();self.worker.join(timeout=8.);self.tray.hide();QApplication.instance().quit()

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
        ctypes.windll.user32.MessageBoxW(None,'Audio Level Keeper 4 już działa. Sprawdź zasobnik systemowy.','Audio Level Keeper',0)
        if mutex:ctypes.windll.kernel32.CloseHandle(mutex)
        return 0
    app=QApplication(sys.argv);app.setQuitOnLastWindowClosed(False)
    window=Window();app.aboutToQuit.connect(window.quit_app);window.show()
    try:return app.exec()
    finally:
        if mutex:ctypes.windll.kernel32.CloseHandle(mutex)

if __name__=='__main__':sys.exit(main())
