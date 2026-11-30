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

from PyQt6.QtCore import (
    Qt, QTimer, QRectF, QPointF, pyqtSignal,
    QPropertyAnimation, QEasingCurve
)
from PyQt6.QtGui import (
    QColor, QPainter, QPen, QPixmap, QIcon
)
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel,
    QPushButton, QVBoxLayout, QHBoxLayout, QFrame,
    QScrollArea, QDoubleSpinBox, QComboBox,
    QCheckBox, QStackedWidget, QGraphicsOpacityEffect,
    QMessageBox, QAbstractSpinBox
)


# ============================================================
# STORAGE / CONFIG
# ============================================================

BASE = Path(os.environ.get(
    'LOCALAPPDATA',
    str(Path.home())
)) / 'AudioLevelKeeper'

BASE.mkdir(parents=True, exist_ok=True)

CONFIG = BASE / 'config.json'

LOG = logging.getLogger('ALK4')
LOG.setLevel(logging.INFO)

fh = RotatingFileHandler(
    BASE / 'app_v4.log',
    maxBytes=2000000,
    backupCount=3,
    encoding='utf-8'
)

fh.setFormatter(
    logging.Formatter(
        '%(asctime)s %(levelname)s %(message)s'
    )
)

LOG.addHandler(fh)

if sys.stdout:
    LOG.addHandler(logging.StreamHandler())


# ============================================================
# NUMERIC SETTINGS
# ============================================================

NUMERIC = {
    'lower': (-58., -110., -4.),
    'upper': (-48., -107., -1.),
    'average': (1.5, .4, 8.),
    'silence': (-75., -95., -30.),
    'real': (-70., -90., -20.),
    'hold': (1.5, .3, 8.),
    'minimum': (5., 0., 90.),
    'maximum': (70., 5., 95.),
    'step': (4., 1., 8.),
    'down': (.4, .2, 3.),
    'up': (1., .4, 5.),
    'anticipation': (.10, 0., .25),
    'ratio': (3., 1., 10.),
    'attack': (.12, .05, 2.),
    'release': (1.5, .2, 8.),
    'reverse': (1.5, .3, 5.),
    'peak': (-6., -24., -1.),
    'smooth': (1.2, .2, 5.),
    'span': (28., 8., 120.),
    'seconds': (20., 5., 60.),
    'center': (-52., -130., 10.),
    'aspect': (2., 1., 4.)
}

NUMERIC.update(
    edge_start=(.8, .5, 1),
    edge_step=(50., 0., 100.),
    visual_hold=(.6, 0., 5.),
    fall_speed=(9., 1., 60.),
    deadband=(.6, 0., 5.),
    window_w=(1150, 810, 4000),
    window_h=(780, 610, 2500)
)

DEFAULT = {
    key: limits[0]
    for key, limits in NUMERIC.items()
}

DEFAULT.update(
    tap='pre',
    restore=True,
    allow_raise=True
)


def normalize(values):
    result = dict(DEFAULT)

    for k, (_, lo, hi) in NUMERIC.items():
        try:
            x = float(values.get(k, result[k]))

            if math.isfinite(x):
                result[k] = max(lo, min(hi, x))

        except (ValueError, TypeError):
            pass

    result['lower'] = min(
        result['lower'],
        result['upper'] - 3.
    )

    result['minimum'] = min(
        result['minimum'],
        result['maximum']
    )

    result['real'] = max(
        result['real'],
        result['silence'] + 3.
    )

    result['tap'] = (
        'post'
        if values.get('tap') == 'post'
        else 'pre'
    )

    result['restore'] = (
        values.get('restore', True) is True
    )

    result['allow_raise'] = (
        values.get('allow_raise', True) is True
    )

    return result


def load():
    try:
        data = json.loads(
            (
                CONFIG
                if CONFIG.exists()
                else BASE / 'settings_v4.json'
            ).read_text(
                encoding='utf-8'
            )
        )

        return normalize(
            data if isinstance(data, dict) else {}
        )

    except FileNotFoundError:
        return dict(DEFAULT)

    except Exception:
        LOG.exception('Odczyt konfiguracji')
        return dict(DEFAULT)


# ============================================================
# SHARED STATE
# ============================================================

class Shared:

    def __init__(self, config):
        self.lock = threading.Lock()
        self.config = dict(config)

        self.history = deque(maxlen=1800)

        self.data = dict(
            enabled=False,
            volume=0.,
            muted=False,
            ready=False,

            output=-120.,
            mean=-120.,
            rms=-120.,
            short=-120.,
            peak=-120.,

            position=0.,

            status='Łączenie z Windows Audio…',
            reason='',

            device='',
            fresh=False
        )

    def settings(self):
        with self.lock:
            return dict(self.config)

    def configure(self, changes):
        with self.lock:
            self.config = normalize({
                **self.config,
                **changes
            })

            return dict(self.config)

    def publish(self, **values):
        with self.lock:
            self.data.update(values)

    def snapshot(self):
        with self.lock:
            return (
                dict(self.data),
                list(self.history)
            )

    def record(self, now, output, mean):
        with self.lock:
            self.history.append(
                (now, output, mean)
            )


# ============================================================
# AUDIO ANALYZER
# ============================================================

class Analyzer:

    def __init__(self, rate, channels):

        if channels not in (1, 2):
            raise RuntimeError(
                'Ustaw wyjście Windows na mono lub stereo; '
                'ta wersja nie mierzy surround.'
            )

        self.rate = rate
        self.channels = channels
        self.filters = []

        meter = Meter(
            rate,
            filter_class='DeMan'
        )

        for f in meter._filters.values():

            sos = tf2sos(
                f.b,
                f.a
            )

            self.filters.append([
                sos,
                np.zeros(
                    (len(sos), 2, channels)
                )
            ])

        self.blocks = deque()
        self.duration = 0.

    def process(self, data, window):

        x = np.frombuffer(
            data,
            dtype=np.float32
        ).reshape(
            -1,
            self.channels
        ).astype(np.float64)

        if not x.size or not np.isfinite(x).all():
            raise RuntimeError(
                'Nieprawidłowy bufor audio'
            )

        rms = 10. * math.log10(
            max(
                float(np.mean(x * x)),
                1e-15
            )
        )

        peak = 20. * math.log10(
            max(
                float(np.max(np.abs(x))),
                1e-12
            )
        )

        y = x

        for item in self.filters:

            y, item[1] = sosfilt(
                item[0],
                y,
                axis=0,
                zi=item[1]
            )

        energy = float(
            np.sum(
                np.mean(
                    y * y,
                    axis=0
                )
            )
        )

        dt = len(x) / self.rate

        self.blocks.append(
            (dt, energy)
        )

        self.duration += dt

        while (
            self.blocks
            and self.duration - self.blocks[0][0] >= 9.
        ):
            self.duration -= (
                self.blocks.popleft()[0]
            )

        def level(seconds):

            remaining = seconds
            numerator = 0.
            length = 0.

            for duration, e in reversed(self.blocks):

                use = min(
                    duration,
                    remaining
                )

                numerator += use * e
                length += use
                remaining -= use

                if remaining <= 0:
                    break

            return -.691 + 10. * math.log10(
                max(
                    numerator / max(
                        length,
                        1e-9
                    ),
                    1e-15
                )
            )

        return dict(
            fast=level(.4),
            average=level(window),
            short=level(3.),
            rms=rms,
            peak=peak
        )


# ============================================================
# DECISION ENGINE
# ============================================================

class Decision:
    """Czysta logika regulatora; bez Qt, COM i odczytu kontrolek."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.hold_until = None
        self.active_since = 0.
        self.active_volume = 0.
        self.last_step = -1e9
        self.last_direction = 0
        self.reverse_until = 0.
        self.filtered = 0.
        self.evidence_since = None
        self.evidence_direction = 0

    def decide(
        self,
        now,
        dt,
        c,
        m,
        volume,
        muted,
        fresh,
        attenuation
    ):

        output = m['fast'] + attenuation
        mean = m['average'] + attenuation

        position = (
            (mean - c['lower'])
            /
            (c['upper'] - c['lower'])
        )

        def result(reason, target=None):
            return dict(
                output=output,
                mean=mean,
                position=position,
                reason=reason,
                target=target
            )

        if not fresh:
            self.reset()

            return result(
                'Brak świeżych pakietów audio — głośność zamrożona'
            )

        if muted or volume <= .001:
            self.reset()

            return result(
                'Windows wyciszony — nie odciszam automatycznie'
            )

        if m['rms'] < c['silence']:
            self.reset()

            return result(
                f"Cisza: RMS {m['rms']:.1f} < "
                f"{c['silence']:.1f} dBFS"
            )

        if self.hold_until is None:

            if m['rms'] < c['real']:
                return result(
                    f"Czekam na dźwięk: RMS "
                    f"{m['rms']:.1f} < "
                    f"{c['real']:.1f} dBFS"
                )

            self.hold_until = now + c['hold']
            self.active_since = self.hold_until
            self.active_volume = volume

        if now < self.hold_until:
            return result(
                f'Powrót dźwięku — HOLD '
                f'{self.hold_until - now:.1f} s'
            )

        pos = 2 * position - 1

        fraction = (
            1.
            if abs(pos) > 1
            else
            c['edge_step'] / 100
            if abs(pos) >= c['edge_start']
            else 0.
        )

        gain = (
            (-1 if pos > 0 else 1)
            *
            max(
                .65,
                2 * (1 - 1 / c['ratio'])
            )
            if fraction and c['ratio'] > 1
            else 0.
        )

        peak_over = (
            m['peak']
            + attenuation
            - c['peak']
        )

        if peak_over > 0:
            gain = min(
                gain,
                -max(.65, peak_over)
            )
            fraction = 1.

        step = (
            c['step']
            * fraction
            / 100
        )

        tau = (
            c['attack']
            if gain < self.filtered
            else c['release']
        )

        alpha = (
            1.
            -
            math.exp(
                -max(0., dt)
                /
                max(.05, tau)
            )
        )

        self.filtered += (
            alpha
            *
            (gain - self.filtered)
        )

        if gain == 0:
            self.filtered = 0.
            self.evidence_direction = 0
            self.evidence_since = None

            return result(
                'Poziom w strefie stabilnej — bez zmian'
            )

        direction = (
            1 if gain > 0 else -1
        )

        if (
            direction > 0
            and not c['allow_raise']
        ):
            return result(
                'Tryb tylko ściszania'
            )

        if (
            direction > 0
            and m['rms'] < c['real']
        ):
            return result(
                'Sygnał poniżej progu realnego '
                'dźwięku — wzrost zablokowany'
            )

        if (
            abs(self.filtered) < .45
            or self.filtered * direction <= 0
        ):
            return result(
                'Wygładzanie reakcji — odchylenie '
                'jeszcze zbyt małe'
            )

        if direction != self.evidence_direction:
            self.evidence_direction = direction
            self.evidence_since = now

        dwell = (
            .15
            if direction < 0
            else .45
        )

        if (
            peak_over <= 0
            and
            now - (self.evidence_since or now)
            < dwell
        ):
            return result(
                'Potwierdzam trwałe odchylenie średniej'
            )

        if (
            direction != self.last_direction
            and
            now < self.reverse_until
        ):
            return result(
                'Blokada zmiany kierunku — '
                'ochrona przed pompowaniem'
            )

        interval = (
            c['down']
            if direction < 0
            else c['up']
        )

        if (
            now - self.last_step
            < interval
        ):
            return result(
                'Oczekiwanie na następny krok regulacji'
            )

        if (
            direction > 0
            and
            now - self.active_since < 2.
            and
            volume >= (
                self.active_volume
                + c['step'] / 100.
                - .001
            )
        ):
            return result(
                'Limit jednego kroku wzrostu '
                'w pierwszych 2 s po HOLD'
            )

        if direction > 0:

            target = max(
                volume,
                min(
                    c['maximum'] / 100.,
                    volume + step
                )
            )

        else:

            target = min(
                volume,
                max(
                    c['minimum'] / 100.,
                    volume - step
                )
            )

        if abs(target - volume) < .001:
            return result(
                'Osiągnięto limit Windows — '
                'sprawdź minimum/maksimum'
            )

        self.last_step = now
        self.last_direction = direction
        self.reverse_until = (
            now + c['reverse']
        )
        self.filtered = 0.

        return result(
            'Podgłaśniam'
            if direction > 0
            else 'Przyciszam',
            target
        )


# ============================================================
# WORKER
# ============================================================

class Worker(threading.Thread):

    def __init__(self, shared):

        super().__init__(daemon=True)

        self.shared = shared
        self.commands = queue.Queue()
        self.stop_event = threading.Event()

        self.enabled = False
        self.original = None

        self.logic = Decision()

        self.test_restore = None

    def command(self, name):
        self.commands.put(name)

    def set_volume(self, endpoint, value):

        if (
            not math.isfinite(value)
            or not 0. <= value <= 1.
        ):
            raise ValueError(
                'Nieprawidłowy poziom głośności'
            )

        endpoint.SetMasterVolumeLevelScalar(
            float(value),
            None
        )

        actual = float(
            endpoint.GetMasterVolumeLevelScalar()
        )

        if abs(actual - value) > .025:
            raise RuntimeError(
                f'Windows nie potwierdził zmiany: '
                f'żądano {value * 100:.0f}%, '
                f'odczyt {actual * 100:.0f}%'
            )

        return actual

    def restore(self, endpoint, force=False):

        if (
            self.original is not None
            and
            (
                force
                or
                self.shared.settings()['restore']
            )
        ):

            value, mute = self.original

            self.set_volume(
                endpoint,
                value
            )

            endpoint.SetMute(
                mute,
                None
            )

        self.original = None

    def handle(self, endpoint):

        now = time.monotonic()

        if (
            self.test_restore is not None
            and
            now >= self.test_restore[0]
        ):

            _, value = self.test_restore

            self.set_volume(
                endpoint,
                value
            )

            self.test_restore = None

            self.shared.publish(
                reason='Test zakończony — '
                       'przywrócono początkowy poziom'
            )

        while True:

            try:
                cmd = self.commands.get_nowait()

            except queue.Empty:
                break

            if cmd == 'toggle':

                if self.test_restore is not None:
                    continue

                self.enabled = not self.enabled
                self.logic.reset()

                if self.enabled:

                    self.original = (
                        float(
                            endpoint.GetMasterVolumeLevelScalar()
                        ),
                        bool(
                            endpoint.GetMute()
                        )
                    )

                else:
                    self.restore(endpoint)

            elif cmd == 'mute':

                endpoint.SetMute(
                    not bool(
                        endpoint.GetMute()
                    ),
                    None
                )

                self.logic.reset()

            elif cmd == 'restore':

                self.enabled = False

                self.restore(
                    endpoint,
                    True
                )

                self.logic.reset()

            elif (
                cmd == 'test'
                and not self.enabled
                and self.test_restore is None
            ):

                current = float(
                    endpoint.GetMasterVolumeLevelScalar()
                )

                if current <= .001:

                    self.shared.publish(
                        reason='Podnieś ręcznie Windows '
                               'powyżej 0%, aby wykonać test'
                    )

                else:

                    actual = self.set_volume(
                        endpoint,
                        max(
                            0.,
                            current - .04
                        )
                    )

                    self.test_restore = (
                        now + 1.,
                        current
                    )

                    self.shared.publish(
                        reason=f'Test sterowania: '
                               f'{current * 100:.0f}% → '
                               f'{actual * 100:.0f}% → '
                               f'powrót za 1 s'
                    )

            self.shared.publish(
                enabled=self.enabled
            )

    def run(self):

        comtypes.CoInitialize()

        endpoint = None
        audio = stream = None

        packets = queue.Queue(
            maxsize=12
        )

        analyzer = None
        last_packet = 0.
        last_update = last_check = (
            time.monotonic()
        )

        retry = 0.

        sample = dict(
            fast=-120.,
            average=-120.,
            short=-120.,
            rms=-120.,
            peak=-120.
        )

        device_id = None
        peak_memory = -120.

        def close_capture():

            nonlocal audio, stream, analyzer, last_packet

            if stream is not None:

                try:
                    stream.stop_stream()
                    stream.close()

                except Exception:
                    LOG.exception(
                        'Zamykanie strumienia'
                    )

                stream = None

            if audio is not None:

                audio.terminate()
                audio = None

            analyzer = None
            last_packet = 0.

            while True:

                try:
                    packets.get_nowait()

                except queue.Empty:
                    break

        try:

            while not self.stop_event.wait(.015):

                now = time.monotonic()

                try:

                    if endpoint is None:

                        device = (
                            AudioUtilities.GetSpeakers()
                        )

                        if device is None:
                            raise RuntimeError(
                                'Brak domyślnego '
                                'wyjścia Windows'
                            )

                        endpoint = device.EndpointVolume
                        device_id = device.id

                        self.shared.publish(
                            ready=True
                        )

                    self.handle(endpoint)

                    if now - last_check > 2.:

                        current = (
                            AudioUtilities.GetSpeakers()
                        )

                        if (
                            current is None
                            or
                            current.id != device_id
                        ):

                            self.enabled = False

                            self.restore(
                                endpoint
                            )

                            close_capture()

                            endpoint = None

                            self.logic.reset()

                            self.shared.publish(
                                ready=False,
                                enabled=False,
                                status='Zmieniono urządzenie — '
                                       'ponowne połączenie'
                            )

                            continue

                        last_check = now

                    if (
                        stream is None
                        and
                        now >= retry
                    ):

                        try:

                            audio = pa.PyAudio()

                            info = (
                                audio.get_default_wasapi_loopback()
                            )

                            rate = int(
                                info['defaultSampleRate']
                            )

                            channels = int(
                                info['maxInputChannels']
                            )

                            analyzer = Analyzer(
                                rate,
                                channels
                            )

                            def callback(
                                data,
                                frames,
                                timing,
                                flags
                            ):

                                item = (
                                    time.monotonic(),
                                    data
                                )

                                try:

                                    packets.put_nowait(
                                        item
                                    )

                                except queue.Full:

                                    try:

                                        packets.get_nowait()

                                        packets.put_nowait(
                                            item
                                        )

                                    except (
                                        queue.Empty,
                                        queue.Full
                                    ):
                                        pass

                                return (
                                    None,
                                    pa.paContinue
                                )

                            stream = audio.open(
                                format=pa.paFloat32,
                                channels=channels,
                                rate=rate,
                                input=True,
                                input_device_index=info['index'],
                                frames_per_buffer=1024,
                                stream_callback=callback
                            )

                            self.shared.publish(
                                device=info['name']
                            )

                        except Exception as exc:

                            LOG.exception(
                                'Otwarcie WASAPI'
                            )

                            close_capture()

                            retry = now + 3.

                            self.shared.publish(
                                status='Błąd przechwytywania audio',
                                reason=str(exc)
                            )

                    if stream is not None:

                        for _ in range(12):

                            try:

                                stamp, data = (
                                    packets.get_nowait()
                                )

                            except queue.Empty:
                                break

                            if now - stamp > .4:
                                continue

                            if (
                                last_packet
                                and
                                stamp - last_packet > .5
                            ):
                                analyzer = Analyzer(
                                    analyzer.rate,
                                    analyzer.channels
                                )

                            sample = analyzer.process(
                                data,
                                self.shared.settings()['average']
                            )

                            last_packet = stamp

                            peak_memory = max(
                                peak_memory,
                                sample['peak']
                            )

                        if not stream.is_active():

                            close_capture()
                            retry = now + 1.

                    if now - last_update < .1:
                        continue

                    dt = (
                        now - last_update
                    )

                    last_update = now

                    c = self.shared.settings()

                    volume = float(
                        endpoint.GetMasterVolumeLevelScalar()
                    )

                    muted = bool(
                        endpoint.GetMute()
                    )

                    db_value = float(
                        endpoint.GetMasterVolumeLevel()
                    )

                    _, db_max, _ = (
                        endpoint.GetVolumeRange()
                    )

                    attenuation = (
                        db_value - db_max
                        if c['tap'] == 'pre'
                        else 0.
                    )

                    fresh = (
                        now - last_packet < .4
                    )

                    m = dict(sample)

                    m['peak'] = (
                        peak_memory
                        if peak_memory > -119
                        else sample['peak']
                    )

                    peak_memory = -120.

                    result = (
                        self.logic.decide(
                            now,
                            dt,
                            c,
                            m,
                            volume,
                            muted,
                            fresh,
                            attenuation
                        )
                        if self.enabled
                        else
                        dict(
                            output=m['fast'] + attenuation,
                            mean=m['average'] + attenuation,
                            position=(
                                (
                                    m['average']
                                    + attenuation
                                    - c['lower']
                                )
                                /
                                (
                                    c['upper']
                                    - c['lower']
                                )
                            ),
                            target=None,
                            reason=(
                                'Włącz regulację, '
                                'aby automatycznie '
                                'zmieniać Windows'
                            )
                        )
                    )

                    if (
                        self.enabled
                        and
                        result['target'] is not None
                    ):

                        old = volume

                        volume = self.set_volume(
                            endpoint,
                            result['target']
                        )

                        result['reason'] += (
                            f' • Windows '
                            f'{old * 100:.0f}% → '
                            f'{volume * 100:.0f}%'
                        )

                        LOG.info(
                            result['reason']
                        )

                    status = (
                        'REGULACJA WŁĄCZONA'
                        if self.enabled
                        else
                        'TYLKO POMIAR'
                    )

                    if stream is None:
                        status = (
                            'BRAK PRZECHWYTYWANIA AUDIO'
                        )

                    self.shared.publish(
                        enabled=self.enabled,
                        volume=volume,
                        muted=muted,
                        ready=True,
                        fresh=fresh,
                        output=result['output'],
                        mean=result['mean'],
                        position=result['position'],
                        rms=m['rms'],
                        short=m['short'],
                        peak=m['peak'],
                        status=status,
                        **(
                            {
                                'reason':
                                result['reason']
                            }
                            if self.test_restore is None
                            else {}
                        )
                    )

                    if fresh:
                        self.shared.record(
                            now,
                            result['output'],
                            result['mean']
                        )

                except Exception as exc:

                    LOG.exception(
                        'Błąd silnika'
                    )

                    self.enabled = False
                    self.logic.reset()

                    self.shared.publish(
                        enabled=False,
                        ready=False,
                        status='BŁĄD WINDOWS AUDIO',
                        reason=str(exc)
                    )

                    if endpoint is not None:

                        try:
                            self.restore(endpoint)

                        except Exception:
                            LOG.exception(
                                'Przywracanie po błędzie'
                            )

                    endpoint = None

                    self.stop_event.wait(1.)

        finally:

            close_capture()

            if endpoint is not None:

                try:

                    if (
                        self.test_restore
                        is not None
                    ):
                        self.set_volume(
                            endpoint,
                            self.test_restore[1]
                        )

                    self.restore(endpoint)

                except Exception:
                    LOG.exception(
                        'Przywracanie przy wyjściu'
                    )

            endpoint = None

            comtypes.CoUninitialize()


# ============================================================
# DARK NEON-PINK UI
# ============================================================

THEME = """
* {
    font-family: "Segoe UI";
    font-size: 13px;
}

QWidget {
    background: #0b0b10;
    color: #eeeaf1;
}

QMainWindow,
QScrollArea,
QScrollArea > QWidget > QWidget {
    background: #0b0b10;
}

QFrame#pane {
    background: #12121a;
    border: 1px solid #25242f;
    border-radius: 18px;
}

QFrame#pane:hover {
    border-color: #302d3b;
}

QLabel {
    background: transparent;
}

QLabel#eyebrow {
    color: #9a94a5;
    font-size: 11px;
    font-weight: 700;
}

QLabel#title {
    color: #f7f3f8;
    font-size: 28px;
    font-weight: 800;
}

QLabel#subtitle {
    color: #96909e;
    font-size: 13px;
}

QLabel#metric {
    color: #f7f3f8;
    font-size: 25px;
    font-weight: 800;
}

QLabel#metricSmall {
    color: #b7afbd;
    font-size: 12px;
}

QLabel#status {
    color: #bdb5c4;
    font-size: 12px;
}

QLabel#pink {
    color: #ff6fae;
}

QPushButton {
    background: #171721;
    color: #e9e4ec;
    border: 1px solid #2d2b37;
    border-radius: 10px;
    padding: 9px 14px;
    min-height: 18px;
    font-weight: 600;
}

QPushButton:hover {
    background: #211d28;
    border-color: #633d54;
}

QPushButton:pressed {
    background: #291d29;
    border-color: #8d4e70;
}

QPushButton:focus {
    border-color: #ff6fae;
}

QPushButton:checked {
    background: #2a1825;
    border-color: #a64e79;
    color: #ff8fbe;
}

QPushButton:disabled {
    color: #625e68;
    background: #111118;
    border-color: #201f28;
}

QPushButton#primary {
    background: #ff6fae;
    color: #170f15;
    border: 0;
    font-weight: 800;
}

QPushButton#primary:hover {
    background: #ff82b7;
}

QPushButton#primary:pressed {
    background: #e95f9b;
}

QPushButton#danger {
    background: #26171f;
    color: #ff8fbe;
    border-color: #66384e;
}

QPushButton#danger:hover {
    background: #331b27;
    border-color: #a34f77;
}

QPushButton#step {
    font-size: 17px;
    font-weight: 800;
    padding: 2px;
    min-width: 38px;
    max-width: 38px;
}

QDoubleSpinBox,
QComboBox {
    background: #111119;
    color: #eeeaf1;
    border: 1px solid #2c2a35;
    border-radius: 9px;
    padding: 8px 10px;
    min-height: 19px;
}

QDoubleSpinBox:hover,
QComboBox:hover {
    border-color: #4a3b47;
}

QDoubleSpinBox:focus,
QComboBox:focus {
    border-color: #ff6fae;
}

QDoubleSpinBox::up-button,
QDoubleSpinBox::down-button {
    width: 0px;
    border: 0px;
}

QComboBox::drop-down {
    width: 28px;
    border: 0;
}

QComboBox QAbstractItemView {
    background: #15151e;
    color: #eeeaf1;
    border: 1px solid #39333e;
    selection-background-color: #3a2030;
    selection-color: #ff9ac4;
    padding: 5px;
}

QCheckBox {
    spacing: 9px;
    color: #d8d1dc;
    padding: 5px 2px;
}

QCheckBox::indicator {
    width: 18px;
    height: 18px;
    border-radius: 5px;
    border: 1px solid #393541;
    background: #111119;
}

QCheckBox::indicator:hover {
    border-color: #8d4e70;
}

QCheckBox::indicator:checked {
    background: #ff6fae;
    border-color: #ff6fae;
}

QScrollArea {
    border: 0;
}

QScrollBar:vertical {
    background: transparent;
    width: 9px;
    margin: 4px;
}

QScrollBar::handle:vertical {
    background: #2c2933;
    border-radius: 4px;
    min-height: 35px;
}

QScrollBar::handle:vertical:hover {
    background: #4a3945;
}

QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical {
    height: 0;
}

QFrame#statusDot {
    background: #ff6fae;
    border-radius: 5px;
}

QFrame#statusDot[ok="true"] {
    background: #68d6a0;
}
"""


# ============================================================
# ICON
# ============================================================

ICON_PATH = (
    Path(
        getattr(
            sys,
            "_MEIPASS",
            Path(__file__).resolve().parent
        )
    )
    / "icon.ico"
)


def app_icon():
    return QIcon(str(ICON_PATH))


# ============================================================
# AUDIO SCOPE
# ============================================================

class Scope(QWidget):

    adjust = pyqtSignal(dict)

    def __init__(self):

        super().__init__()

        self.setMinimumHeight(300)
        self.setFocusPolicy(
            Qt.FocusPolicy.StrongFocus
        )

        self.c = dict(DEFAULT)

        self.value = None
        self.target = None
        self.quiet = None
        self.drag = None

        self.last = time.monotonic()

        self.setAccessibleName(
            'Wykres poziomu dźwięku'
        )

    def box(self):

        return QRectF(
            62,
            28,
            max(
                1,
                self.width() - 86
            ),
            max(
                1,
                self.height() - 65
            )
        )

    def y(self, v):

        r = self.box()

        return (
            r.center().y()
            -
            (
                v - self.c['center']
            )
            *
            r.height()
            /
            self.c['span']
        )

    def fit(self):

        c = self.c

        self.adjust.emit(
            dict(
                center=(
                    c['lower']
                    +
                    c['upper']
                ) / 2,

                span=(
                    c['upper']
                    -
                    c['lower']
                    +
                    10
                )
            )
        )

    def zoom(self, f, at=.5):

        c = self.c

        span = max(
            8,
            min(
                120,
                c['span'] * f
            )
        )

        self.adjust.emit(
            dict(
                span=span,
                center=(
                    c['center']
                    +
                    (.5 - at)
                    *
                    (
                        c['span']
                        -
                        span
                    )
                )
            )
        )

    def tick(self, c, level):

        self.c = c

        now = time.monotonic()

        dt = min(
            .25,
            now - self.last
        )

        self.last = now

        if level is not None:

            self.quiet = None

            if (
                self.target is None
                or
                abs(
                    level - self.target
                ) >= c['deadband']
            ):
                self.target = level

            if self.value is None:
                self.value = self.target

            tau = (
                c['smooth']
                *
                (
                    1
                    if self.target >= self.value
                    else 1.5
                )
            )

            self.value += (
                self.target
                -
                self.value
            ) * (
                -math.expm1(
                    -dt / tau
                )
            )

        else:

            self.target = None

            if self.quiet is None:
                self.quiet = now

            if (
                self.value is not None
                and
                now - self.quiet
                >= c['visual_hold']
            ):

                floor = (
                    c['center']
                    -
                    c['span'] / 2
                )

                self.value = min(
                    self.value,
                    max(
                        floor,
                        self.value
                        -
                        c['fall_speed']
                        *
                        dt
                    )
                )

        self.update()

    def paintEvent(self, e):

        p = QPainter(self)

        p.setRenderHint(
            QPainter.RenderHint.Antialiasing
        )

        p.fillRect(
            self.rect(),
            QColor('#101018')
        )

        r = self.box()
        c = self.c

        p.setPen(
            Qt.PenStyle.NoPen
        )

        p.setBrush(
            QColor('#0d0d13')
        )

        p.drawRoundedRect(
            r,
            12,
            12
        )

        p.save()
        p.setClipRect(r)

        band_top = self.y(
            c['upper']
        )

        band_bottom = self.y(
            c['lower']
        )

        p.setBrush(
            QColor('#291827')
        )

        p.drawRect(
            QRectF(
                r.left(),
                band_top,
                r.width(),
                band_bottom - band_top
            )
        )

        for n in range(
            math.ceil(
                (
                    c['center']
                    -
                    c['span'] / 2
                ) / 5
            ) * 5,

            math.floor(
                c['center']
                +
                c['span'] / 2
            ) + 1,

            5
        ):

            y = self.y(n)

            alpha = (
                55
                if n % 10
                else
                85
            )

            p.setPen(
                QPen(
                    QColor(
                        255,
                        111,
                        174,
                        alpha
                    ),
                    1
                )
            )

            p.drawLine(
                QPointF(
                    r.left(),
                    y
                ),
                QPointF(
                    r.right(),
                    y
                )
            )

        p.setPen(
            QPen(
                QColor('#292731'),
                1
            )
        )

        for x in range(
            int(r.left() + 45),
            int(r.right()),
            80
        ):

            p.drawLine(
                QPointF(
                    x,
                    r.top()
                ),
                QPointF(
                    x,
                    r.bottom()
                )
            )

        p.restore()

        stride = (
            5
            if c['span'] <= 45
            else 10
        )

        start = (
            math.ceil(
                (
                    c['center']
                    -
                    c['span'] / 2
                ) / stride
            )
            *
            stride
        )

        end = math.floor(
            c['center']
            +
            c['span'] / 2
        )

        for n in range(
            start,
            end + 1,
            stride
        ):

            y = self.y(n)

            p.setPen(
                QColor('#817b89')
            )

            p.drawText(
                QRectF(
                    0,
                    y - 10,
                    52,
                    20
                ),
                Qt.AlignmentFlag.AlignRight
                |
                Qt.AlignmentFlag.AlignVCenter,
                str(n)
            )

        for key, title in [
            ('upper', 'Górna granica'),
            ('lower', 'Dolna granica')
        ]:

            actual = self.y(
                c[key]
            )

            y = max(
                r.top() + 2,
                min(
                    r.bottom() - 2,
                    actual
                )
            )

            p.setPen(
                QPen(
                    QColor('#ff6fae'),
                    2
                )
            )

            p.drawLine(
                QPointF(
                    r.left(),
                    y
                ),
                QPointF(
                    r.right(),
                    y
                )
            )

            p.setPen(
                QColor('#ff91bc')
            )

            p.drawText(
                QPointF(
                    r.left() + 10,
                    max(
                        r.top() + 15,
                        y - 5
                    )
                ),
                title
                +
                (
                    ' · poza widokiem'
                    if y != actual
                    else ''
                )
            )

        if self.value is not None:

            y = max(
                r.top() + 3,
                min(
                    r.bottom() - 3,
                    self.y(self.value)
                )
            )

            p.setPen(
                QPen(
                    QColor('#ff9ac4'),
                    3
                )
            )

            p.drawLine(
                QPointF(
                    r.left(),
                    y
                ),
                QPointF(
                    r.right(),
                    y
                )
            )

            p.setPen(
                Qt.PenStyle.NoPen
            )

            p.setBrush(
                QColor('#ff6fae')
            )

            p.drawEllipse(
                QPointF(
                    r.center().x(),
                    y
                ),
                7,
                7
            )

            p.setBrush(
                QColor('#ffd0e2')
            )

            p.drawEllipse(
                QPointF(
                    r.center().x(),
                    y
                ),
                3,
                3
            )

        p.setPen(
            QColor('#777180')
        )

        p.drawText(
            QPointF(
                r.left(),
                r.bottom() + 23
            ),
            'POZIOM DŹWIĘKU  ·  przewijaj, aby zmienić skalę'
        )

        p.end()

    def wheelEvent(self, e):

        if (
            not self.box().contains(
                e.position()
            )
            or
            not e.angleDelta().y()
        ):
            e.ignore()
            return

        self.zoom(
            1.15 ** (
                -e.angleDelta().y() / 120
            ),
            (
                e.position().y()
                -
                self.box().top()
            )
            /
            self.box().height()
        )

        e.accept()

    def mousePressEvent(self, e):

        if not self.box().contains(
            e.position()
        ):
            return

        btn = e.button()
        y = e.position().y()
        c = self.c

        if btn == Qt.MouseButton.RightButton:

            mode = 'axis'

        elif btn == Qt.MouseButton.LeftButton:

            edge = min(
                ('lower', 'upper'),
                key=lambda k:
                abs(
                    y - self.y(c[k])
                )
            )

            mode = (
                edge
                if abs(
                    y - self.y(c[edge])
                ) < 9
                else
                'band'
                if (
                    self.y(c['upper'])
                    <= y
                    <= self.y(c['lower'])
                )
                else
                'axis'
            )

        else:
            return

        self.drag = (
            mode,
            y,
            c.copy()
        )

        self.setCursor(
            Qt.CursorShape.ClosedHandCursor
        )

    def mouseMoveEvent(self, e):

        if self.drag is None:
            return

        mode, y, c = self.drag

        d = (
            (
                y
                -
                e.position().y()
            )
            *
            c['span']
            /
            self.box().height()
        )

        a = c['lower']
        b = c['upper']

        if mode == 'axis':

            self.adjust.emit(
                dict(
                    center=c['center'] - d
                )
            )

        elif mode == 'band':

            d = max(
                -110 - a,
                min(
                    -1 - b,
                    d
                )
            )

            self.adjust.emit(
                dict(
                    lower=round(
                        a + d,
                        2
                    ),
                    upper=round(
                        b + d,
                        2
                    )
                )
            )

        elif mode == 'lower':

            self.adjust.emit(
                dict(
                    lower=round(
                        max(
                            -110,
                            min(
                                b - 3,
                                a + d
                            )
                        ),
                        2
                    )
                )
            )

        else:

            self.adjust.emit(
                dict(
                    upper=round(
                        min(
                            -1,
                            max(
                                a + 3,
                                b + d
                            )
                        ),
                        2
                    )
                )
            )

    def mouseReleaseEvent(self, e):

        self.drag = None
        self.unsetCursor()


# ============================================================
# SETTINGS GROUPS
# ============================================================

GROUPS = {

    'Reakcja przy granicach': [
        (
            'edge_start',
            'Jak blisko granicy zacząć',
            '',
            '0,80 oznacza reakcję już przy −0,80 lub +0,80.'
        ),

        (
            'edge_step',
            'Część zwykłego skoku',
            ' %',
            '50% ze skoku 4 pkt proc. daje 2 pkt proc. Ustaw 0%, aby korygować dopiero poza pasem.'
        )
    ],

    'Przerwy i cisza': [
        (
            'silence',
            'Kiedy uznać, że jest cicho',
            ' dBFS',
            'Poniżej tego poziomu aplikacja nie zmienia głośności.'
        ),

        (
            'real',
            'Jak wyraźny ma być powrót dźwięku',
            ' dBFS',
            'Cichszy sygnał nie spowoduje podgłośnienia.'
        ),

        (
            'hold',
            'Ile poczekać po ciszy',
            ' s',
            'Zapobiega reakcjom na pojedyncze krótkie dźwięki.'
        )
    ],

    'Tempo działania': [
        (
            'average',
            'Jak długo uśredniać dźwięk',
            ' s',
            'Dłużej oznacza mniej reakcji na krótkie zmiany.'
        ),

        (
            'down',
            'Odstęp między ściszeniami',
            ' s',
            'Minimalny czas przed następnym ściszeniem.'
        ),

        (
            'up',
            'Odstęp między podgłośnieniami',
            ' s',
            'Minimalny czas przed kolejnym podgłośnieniem.'
        ),

        (
            'reverse',
            'Pauza przed zmianą kierunku',
            ' s',
            'Ogranicza naprzemienne podgłaśnianie i ściszanie.'
        ),

        (
            'attack',
            'Opóźnienie reakcji na wzrost',
            ' s',
            'Większa wartość łagodzi reakcję.'
        ),

        (
            'release',
            'Opóźnienie reakcji na spadek',
            ' s',
            'Większa wartość łagodzi reakcję.'
        ),

        (
            'peak',
            'Kiedy reagować na nagły skok',
            ' dBFS',
            'Wykryty skok może wywołać pełne ściszenie. Nie jest to limiter.'
        )
    ],

    'Płynność wykresu': [
        (
            'smooth',
            'Wygładzanie linii',
            ' s',
            'Zmienia tylko sposób rysowania.'
        ),

        (
            'deadband',
            'Pomijaj małe wahania',
            ' pkt',
            'Nie przesuwaj linii dla zmian mniejszych od tej wartości.'
        ),

        (
            'visual_hold',
            'Zatrzymanie linii po zaniku',
            ' s',
            'Przez ten czas linia nie opada.'
        ),

        (
            'fall_speed',
            'Tempo opadania przy ciszy',
            ' pkt/s',
            'Mniejsza liczba daje wolniejsze opadanie.'
        )
    ]
}


# ============================================================
# MAIN WINDOW
# ============================================================

class Window(QMainWindow):
    def card(self):

        w = QFrame()

        w.setObjectName(
            'pane'
        )

        l = QVBoxLayout(
            w
        )

        l.setContentsMargins(
            18,
            17,
            18,
            17
        )

        l.setSpacing(
            11
        )

        return w, l

    def button(
        self,
        l,
        text,
        action
    ):

        b = QPushButton(
            text
        )

        b.clicked.connect(
            action
        )

        l.addWidget(
            b
        )

        return b

    def field(
        self,
        l,
        k,
        title,
        unit,
        desc=''
    ):

        _, lo, hi = NUMERIC[k]

        w = self.spinner(
            l,
            title,
            lo,
            hi,
            unit,
            .05
            if k == 'edge_start'
            else
            .1
            if unit == ' s'
            else
            1
        )

        self.fields[k] = w

        w.valueChanged.connect(
            lambda v, key=k:
            self.change(
                {key: v}
            )
        )

        w.setToolTip(
            desc
        )

        if desc:

            self.label(
                l,
                desc,
                10,
                'subtitle'
            )

    def toggle(self):

        self.pending = (
            time.monotonic()
            +
            .35
        )

        self.power.setEnabled(
            False
        )

        self.worker.command(
            'toggle'
        )

    def from_center(self):

        if self.syncing:
            return

        width = self.width.value()

        low = max(
            -110,
            min(
                -1 - width,
                self.mid.value()
                -
                width / 2
            )
        )

        self.change(
            dict(
                lower=low,
                upper=low + width
            )
        )

    def calibrate(self):

        d = self.shared.snapshot()[0]
        c = self.shared.settings()
        m = d['mean']

        if (
            not d['fresh']
            or
            d['muted']
            or
            d['rms'] < c['real']
            or
            not -110 <= m <= -1
        ):

            QMessageBox.information(
                self,
                'Brak odczytu',
                'Odtwórz typowy fragment przy wygodnej głośności i spróbuj ponownie.'
            )

            return

        width = (
            c['upper']
            -
            c['lower']
        )

        a = max(
            -110,
            min(
                -1 - width,
                m - width / 2
            )
        )

        self.change(
            dict(
                lower=a,
                upper=a + width
            )
        )

        self.scope.fit()

    def reset(self):

        if QMessageBox.question(
            self,
            'Reset',
            'Przywrócić ustawienia domyślne?'
        ) == QMessageBox.StandardButton.Yes:

            self.change(
                dict(DEFAULT)
            )

    def change(self, values):

        if self.syncing:
            return

        c = self.shared.settings()

        for key, other, gap, compare in [
            (
                'lower',
                'upper',
                -3,
                min
            ),

            (
                'upper',
                'lower',
                3,
                max
            ),

            (
                'minimum',
                'maximum',
                0,
                min
            ),

            (
                'maximum',
                'minimum',
                0,
                max
            ),

            (
                'silence',
                'real',
                -3,
                min
            ),

            (
                'real',
                'silence',
                3,
                max
            )
        ]:

            if set(values) == {key}:

                values[key] = compare(
                    values[key],
                    c[other] + gap
                )

        self.shared.configure(
            values
        )

        self.sync()

        self.saver.start(
            400
        )

    def sync(self):

        c = self.shared.settings()

        self.syncing = True

        try:

            for k, w in self.fields.items():
                w.setValue(
                    c[k]
                )

            for k, w in self.toggles.items():
                w.setChecked(
                    c[k]
                )

            self.tap.setCurrentIndex(
                self.tap.findData(
                    c['tap']
                )
            )

            self.mid.setValue(
                (
                    c['lower']
                    +
                    c['upper']
                ) / 2
            )

            self.width.setValue(
                c['upper']
                -
                c['lower']
            )

            self.scope.c = c
            self.scope.update()

        finally:

            self.syncing = False

    def save(self):

        size = (
            self.normalGeometry().size()
            if self.isMaximized()
            else
            self.size()
        )

        try:

            tmp = CONFIG.with_suffix(
                '.keep.tmp'
            )

            tmp.write_text(
                json.dumps(
                    dict(
                        self.shared.settings(),
                        window_w=size.width(),
                        window_h=size.height()
                    ),
                    indent=2,
                    ensure_ascii=False
                ),
                encoding='utf-8'
            )

            os.replace(
                tmp,
                CONFIG
            )

            self.save_note = ''

        except OSError:

            LOG.exception(
                'Zapis ustawień'
            )

            self.save_note = (
                ' · Nie zapisano ustawień'
            )

    def closeEvent(self, e):

        self.quit_app()
        e.accept()

    def quit_app(self):

        if self.quitting:
            return

        self.quitting = True

        self.saver.stop()
        self.timer.stop()

        self.save()

        self.worker.stop_event.set()

        self.worker.join(
            timeout=5
        )

        QApplication.instance().quit()


from PyQt6.QtCore import QVariantAnimation
from PyQt6.QtGui import QPainterPath
from PyQt6.QtWidgets import QDialog, QListWidget, QAbstractButton

DEFAULT['trace'] = False
_base_normalize = normalize

def normalize(values):
    c = _base_normalize(values)
    c['trace'] = values.get('trace') is True
    return c

THEME += """
QWidget { background-color:#111118; color:#f5edf6; }
QLabel { background:transparent; }
QFrame#pane { background:#171720; border:1px solid #2a2835; border-radius:14px; }
QListWidget#nav { background:#191923; border:1px solid #2c2938; border-radius:12px; padding:5px; outline:0; }
QListWidget#nav::item { padding:12px; border-radius:7px; }
QListWidget#nav::item:selected { background:#382639; color:#ff9bc9; }
QLabel#pageTitle { font-size:23px; font-weight:bold; }
QLabel#groupTitle { color:#bdb0c4; font-weight:bold; padding-top:12px; }
QFrame#settingRow { border-bottom:1px solid #2b2835; }
QDoubleSpinBox#number { background:#211e2b; border:1px solid #3b3446; border-radius:9px; padding:4px 10px; font-family:Consolas; }
QDoubleSpinBox#number:focus { border-color:#ff6fae; }
QDoubleSpinBox#number QLineEdit { background:transparent; border:0; }
QPushButton#power { background:#ff6fae; color:#23121c; border:1px solid #ff91c2; border-radius:9px; padding:10px 15px; font-weight:bold; }
QPushButton#power:checked { background:#47263c; color:#ffc0df; border-color:#955276; }
QPushButton#power:disabled { background:#25232e; color:#a49aaa; border-color:#3a3445; }
QPushButton#power:focus { border-color:#fff0f8; }
QLabel#meterValue { font-size:23px; font-weight:bold; }
"""

class Number(QDoubleSpinBox):
    def wheelEvent(self, e):
        e.ignore()

class Select(QComboBox):
    def wheelEvent(self, e):
        e.ignore()

class Switch(QAbstractButton):
    def __init__(self, title):
        super().__init__()
        self.setAccessibleName(title)
        self.setCheckable(True)
        self.setFixedSize(52, 30)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.progress = 0.
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(150)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self.frame)
        self.toggled.connect(self.animate)

    def frame(self, value):
        self.progress = value
        self.update()

    def animate(self, on):
        self.animation.stop()
        self.animation.setStartValue(self.progress)
        self.animation.setEndValue(float(on))
        self.animation.start()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.progress
        p.setPen(QPen(QColor('#fff0fa' if self.hasFocus() else '#615369'), 1))
        p.setBrush(QColor(int(52+203*t), int(47+64*t), int(64+110*t)))
        p.drawRoundedRect(QRectF(2, 3, 48, 24), 12, 12)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor('#fff0f7'))
        p.drawEllipse(QPointF(14+24*t, 15), 8, 8)

class StudioScope(Scope):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.samples = deque(maxlen=2400)
        self.now = time.monotonic()
        self.setMinimumHeight(220)

    def box(self):
        return QRectF(52, 14, max(1, self.width()-76), max(1, self.height()-46))

    def wheelEvent(self, e):
        if self.owner.panel.isVisible():
            e.accept()
        else:
            super().wheelEvent(e)

    def tick(self, c, level):
        self.now = time.monotonic()
        super().tick(c, level)
        if self.value is not None:
            self.samples.append((self.now, self.value))
        while len(self.samples)>1 and self.samples[1][0]<self.now-60:
            self.samples.popleft()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r, c = self.box(), self.c
        x = r.center().x()
        low, high = c['center']-c['span']/2, c['center']+c['span']/2
        step = 2 if c['span'] <= 14 else 5 if c['span'] <= 45 else 10
        ticks = range(math.ceil(low/step)*step, math.floor(high)+1, step)
        p.fillRect(r,QColor('#101017'))
        p.save()
        p.setClipRect(r)
        a,b = self.y(c['upper']), self.y(c['lower'])
        p.fillRect(QRectF(r.left(),a,r.width(),b-a),QColor('#2a1929'))
        p.setPen(QPen(QColor('#2c2937'),1))
        for n in ticks:
            y = self.y(n)
            p.drawLine(QPointF(r.left(),y),QPointF(r.right(),y))
        for i in range(1,8):
            gx=r.left()+i*r.width()/8
            p.drawLine(QPointF(gx,r.top()),QPointF(gx,r.bottom()))
        p.setPen(QPen(QColor('#965574'),1,Qt.PenStyle.DashLine))
        for y in (a,b):
            p.drawLine(QPointF(r.left(),y),QPointF(r.right(),y))
        if self.value is not None:
            def sy(v):
                return max(r.top()+6,min(r.bottom()-6,self.y(v)))
            y=sy(self.value)
            p.setPen(QPen(QColor('#ff6fae'),2))
            if c['trace']:
                path=QPainterPath(QPointF(x,y))
                for stamp,v in reversed(self.samples):
                    age=self.now-stamp
                    path.lineTo(x-age*r.width()/(2*c['seconds']),sy(v))
                    if age>=c['seconds']:
                        break
                p.drawPath(path)
            else:
                p.drawLine(QPointF(r.left(),y),QPointF(r.right(),y))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255,111,174,55))
            p.drawEllipse(QPointF(x,y),9,9)
            p.setBrush(QColor('#ffd9eb'))
            p.drawEllipse(QPointF(x,y),4,4)
        p.restore()
        p.setPen(QColor('#aca4b5'))
        for n in ticks:
            p.drawText(QRectF(0,self.y(n)-9,44,18),Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter,str(n))
        if c['trace']:
            for px,text in ((r.left(),f'−{c["seconds"]:g} s'),((r.left()+x)/2,f'−{c["seconds"]/2:g} s'),(x,'Teraz')):
                p.drawText(QRectF(px-38,r.bottom()+6,76,20),Qt.AlignmentFlag.AlignCenter,text)

class Studio(Window):
    def __init__(self):
        QMainWindow.__init__(self)
        self.shared=Shared(load())
        self.worker=Worker(self.shared)
        self.fields,self.toggles={},{}
        self.syncing=self.quitting=False
        self.pending,self.save_note=0.,''
        c=self.shared.settings()
        self.resize(int(c['window_w']),int(c['window_h']))
        self.setMinimumSize(640,440)
        self.setWindowTitle('Audio Keeper')
        self.setWindowIcon(app_icon())
        root=QWidget()
        self.setCentralWidget(root)
        layout=QVBoxLayout(root)
        layout.setContentsMargins(16,12,16,14)
        card, content=self.card()
        layout.addWidget(card,1)
        self.scope=StudioScope(self)
        self.scope.adjust.connect(self.change)
        content.addWidget(self.scope,1)
        meters=QHBoxLayout()
        content.addLayout(meters)
        self.reading=self.add_metric(meters,'Poziom dźwięku')
        self.volume=self.add_metric(meters,'Głośność Windows')
        self.position=self.add_metric(meters,'Pozycja w paśmie')
        bar=QHBoxLayout()
        layout.addLayout(bar)
        self.power=QPushButton('Włącz automatykę')
        self.power.setObjectName('power')
        self.power.setCheckable(True)
        self.power.setMinimumWidth(170)
        self.power.clicked.connect(self.request_toggle)
        bar.addWidget(self.power)
        self.mute=self.button(bar,'Wycisz',lambda: self.worker.command('mute'))
        bar.addStretch()
        self.button(bar,'Ustawienia…',lambda: self.panel.show())
        self.state=QLabel()
        layout.addWidget(self.state)
        self.build_panel()
        self.saver=QTimer(self)
        self.saver.setSingleShot(True)
        self.saver.timeout.connect(self.save)
        self.sync()
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(33)
        self.worker.start()
        self.refresh()

    def add_metric(self, row, title):
        col=QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(QLabel(title))
        value=QLabel('—')
        value.setObjectName('meterValue')
        col.addWidget(value)
        row.addLayout(col,1)
        return value

    def request_toggle(self, checked):
        self.power.setChecked(not checked)
        self.power.setText('Przełączanie…')
        self.toggle()

    def setting_row(self, parent, title, widget):
        frame=QFrame()
        frame.setObjectName('settingRow')
        row=QHBoxLayout(frame)
        row.setContentsMargins(0,5,0,5)
        label=QLabel(title)
        label.setWordWrap(True)
        label.setBuddy(widget)
        row.addWidget(label,1)
        row.addWidget(widget)
        parent.addWidget(frame)

    def spinner(self, parent, title, lo, hi, unit, step=1.):
        w=Number()
        w.setObjectName('number')
        w.setAccessibleName(title)
        w.setDecimals(2)
        w.setRange(lo,hi)
        w.setSuffix(unit)
        w.setSingleStep(step)
        w.setKeyboardTracking(False)
        w.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        w.setAlignment(Qt.AlignmentFlag.AlignRight)
        w.setFixedSize(146,34)
        self.setting_row(parent,title,w)
        return w

    def switch_row(self,parent,key,title):
        w=Switch(title)
        self.toggles[key]=w
        self.setting_row(parent,title,w)
        w.toggled.connect(lambda on: self.change({key:on}))

    def build_panel(self):
        self.panel=QDialog(self)
        self.panel.setWindowTitle('Ustawienia · Audio Keeper')
        self.panel.setWindowIcon(app_icon())
        self.panel.setWindowModality(Qt.WindowModality.WindowModal)
        self.panel.resize(680,600)
        self.panel.setMinimumSize(500,390)
        outer=QVBoxLayout(self.panel)
        outer.setContentsMargins(16,16,16,16)
        body=QHBoxLayout()
        body.setSpacing(18)
        outer.addLayout(body,1)
        nav=QListWidget()
        nav.setObjectName('nav')
        nav.setFixedWidth(128)
        nav.setAccessibleName('Sekcje ustawień')
        nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body.addWidget(nav)
        pages=QStackedWidget()
        body.addWidget(pages,1)

        def page(title):
            scroll=QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            content=QWidget()
            form=QVBoxLayout(content)
            form.setContentsMargins(0,0,10,8)
            form.setSpacing(4)
            label=QLabel(title)
            label.setObjectName('pageTitle')
            form.addWidget(label)
            form.addSpacing(8)
            scroll.setWidget(content)
            pages.addWidget(scroll)
            nav.addItem(title)
            return form

        def section(form,title):
            label=QLabel(title)
            label.setObjectName('groupTitle')
            form.addWidget(label)

        graph=page('Wykres')
        self.switch_row(graph,'trace','Przebieg w lewo')
        for key,title,unit in [('seconds','Długość historii',' s'),('center','Środek skali',' pkt'),('span','Rozpiętość skali',' pkt')]:
            self.field(graph,key,title,unit)
        section(graph,'Płynność')
        for key,title,unit,desc in GROUPS['Płynność wykresu']:
            self.field(graph,key,title,unit)
            self.fields[key].setToolTip(desc)
        self.button(graph,'Dopasuj skalę do pasma',self.scope.fit)
        graph.addStretch()

        reg=page('Regulacja')
        self.switch_row(reg,'allow_raise','Pozwalaj podgłaśniać')
        self.switch_row(reg,'restore','Przywracaj głośność po wyłączeniu')
        section(reg,'Pasmo docelowe')
        self.field(reg,'lower','Dolna granica',' pkt')
        self.field(reg,'upper','Górna granica',' pkt')
        self.mid=self.spinner(reg,'Środek pasma',-108.5,-2.5,' pkt')
        self.width=self.spinner(reg,'Szerokość pasma',3,109,' pkt')
        self.mid.valueChanged.connect(self.from_center)
        self.width.valueChanged.connect(self.from_center)
        presets=Select()
        presets.addItems(['Wybierz preset…','Ciszej · −58 / −48','Średnio · −45 / −35','Głośniej · −38 / −30'])
        def preset(i):
            if i:
                a,b=[(-58,-48),(-45,-35),(-38,-30)][i-1]
                self.change(dict(lower=a,upper=b,center=(a+b)/2,span=b-a+10))
                presets.setCurrentIndex(0)
        presets.activated.connect(preset)
        reg.addWidget(presets)
        self.button(reg,'Kalibruj z bieżącego poziomu',self.calibrate)
        section(reg,'Głośność Windows')
        for key,title,unit in [('minimum','Minimum',' %'),('maximum','Maksimum',' %'),('step','Krok regulacji',' pkt proc.')]:
            self.field(reg,key,title,unit)
        for group, fields in GROUPS.items():
            if group=='Płynność wykresu':
                continue
            section(reg,group)
            for key,title,unit,desc in fields:
                self.field(reg,key,title,unit)
                self.fields[key].setToolTip(desc)
        reg.addStretch()

        audio=page('Audio')
        self.tap=Select()
        self.tap.addItem('Przed suwakiem Windows','pre')
        self.tap.addItem('Po suwaku Windows','post')
        self.tap.currentIndexChanged.connect(lambda: self.change({'tap':self.tap.currentData()}))
        audio.addWidget(self.tap)
        self.details=QLabel('—')
        self.details.setWordWrap(True)
        audio.addWidget(self.details)
        self.test=self.button(audio,'Test sterowania',lambda: self.worker.command('test'))
        self.restore_button=self.button(audio,'Zatrzymaj i przywróć głośność',lambda: self.worker.command('restore'))
        self.button(audio,'Ustawienia domyślne',self.reset)
        audio.addStretch()
        nav.currentRowChanged.connect(pages.setCurrentIndex)
        nav.setCurrentRow(0)
        footer=QHBoxLayout()
        footer.addStretch()
        self.button(footer,'Zamknij',self.panel.close)
        outer.addLayout(footer)
        for button in self.panel.findChildren(QPushButton):
            button.setAutoDefault(False)

    def refresh(self):
        with self.shared.lock:
            d,c=dict(self.shared.data),dict(self.shared.config)
        ok=d['ready'] and d['fresh'] and not d['muted'] and d['rms']>c['silence']
        self.scope.tick(c,d['output'] if ok else None)
        self.reading.setText(f'{self.scope.value:.1f} pkt' if ok else '—')
        self.volume.setText(f"{d['volume']:.0%}" if d['ready'] else '—')
        self.position.setText(f"{2*d['position']-1:+.2f}" if ok else '—')
        pending=time.monotonic()<self.pending
        self.power.setChecked(d['enabled'])
        self.power.setEnabled(d['ready'] and not pending)
        self.power.setText('Przełączanie…' if pending else 'Wyłącz automatykę' if d['enabled'] else 'Włącz automatykę')
        self.mute.setEnabled(d['ready'])
        self.mute.setText('Odcisz' if d['muted'] else 'Wycisz')
        self.test.setEnabled(d['ready'] and not d['enabled'])
        self.restore_button.setEnabled(d['ready'])
        self.tap.setEnabled(not d['enabled'])
        self.fields['seconds'].setEnabled(c['trace'])
        self.state.setText(d['status']+self.save_note)
        self.state.setToolTip(d['reason'])
        self.details.setText(f"{d['device']}\nLUFS-S {d['short']:.1f} · RMS {d['rms']:.1f} dBFS · szczyt {d['peak']:.1f} dBFS\n{d['reason']}")


def main():

    if sys.platform != 'win32':
        raise SystemExit(
            'Wymagany Windows 10/11 x64.'
        )

    import ctypes
    from ctypes import wintypes

    ctypes.windll.kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.LPCWSTR
    ]

    ctypes.windll.kernel32.CreateMutexW.restype = (
        wintypes.HANDLE
    )

    ctypes.windll.kernel32.CloseHandle.argtypes = [
        wintypes.HANDLE
    ]

    ctypes.windll.kernel32.CloseHandle.restype = (
        wintypes.BOOL
    )

    mutex = (
        ctypes.windll.kernel32.CreateMutexW(
            None,
            False,
            'Local\\AudioLevelKeeper4'
        )
    )

    if (
        ctypes.windll.kernel32.GetLastError()
        == 183
    ):

        ctypes.windll.user32.MessageBoxW(
            None,
            'Zamknij wcześniej uruchomioną wersję AudioKeepera.',
            'Audio Level Keeper',
            0
        )

        if mutex:
            ctypes.windll.kernel32.CloseHandle(
                mutex
            )

        return 0

    app = QApplication(
        sys.argv
    )

    app.setQuitOnLastWindowClosed(
        False
    )

    app.setStyle(
        'Fusion'
    )

    app.setStyleSheet(
        THEME
    )

    app.setWindowIcon(
        app_icon()
    )

    window = Studio()

    app.aboutToQuit.connect(
        window.quit_app
    )

    window.show()

    try:

        return app.exec()

    finally:

        if mutex:
            ctypes.windll.kernel32.CloseHandle(
                mutex
            )


if __name__ == '__main__':
    sys.exit(main())