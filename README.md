# AudioKeeper

AudioKeeper to aplikacja dla Windows, która monitoruje dźwięk odtwarzany przez system i opcjonalnie reguluje głośność wyjścia, aby utrzymać poziom dźwięku w wybranym paśmie. Możesz używać jej jako samego miernika albo włączyć automatykę, gdy różnice głośności między materiałami wymagają częstego sięgania po suwak Windows.

> AudioKeeper zmienia głośność wyjścia Windows. Nie edytuje plików audio i nie reguluje głośności każdej aplikacji osobno.

## Funkcje

- Pomiar dźwięku systemowego w czasie rzeczywistym przez WASAPI Loopback — bez używania mikrofonu.
- Wykres z dwoma trybami: linia pozioma lub przebieg, w którym aktualna kropka pozostaje na środku, a historia przesuwa się w lewo.
- Regulowane pasmo docelowe, minimalna i maksymalna głośność Windows oraz krok regulacji.
- Opcja wyłączenia automatycznego podgłaśniania, jeśli aplikacja ma tylko ściszać zbyt głośny dźwięk.
- Opcjonalne przywracanie wcześniejszej głośności po wyłączeniu automatyki.
- Osobny panel ustawień wykresu, regulacji i pomiaru audio.
- Automatyczny zapis konfiguracji między uruchomieniami.

## Szybki start

### Uruchomienie pliku EXE

Jeśli masz gotowy `AudioKeeper.exe`, uruchom go dwuklikiem. Wersja zbudowana w trybie `--onefile` nie wymaga instalowania Pythona ani kopiowania dodatkowych plików obok `.exe`.

### Uruchomienie ze źródeł

Wymagania: Windows 10 lub 11 x64, Python 3.11 lub 3.12 x64 oraz wyjście audio ustawione na stereo albo mono. Uruchom poniższe polecenia w PowerShellu, w katalogu zawierającym `AudioKeeper.py`:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install PyQt6 numpy scipy pyloudnorm pyaudiowpatch comtypes pycaw
.\.venv\Scripts\python.exe .\AudioKeeper.py
```

Jeśli używasz Pythona 3.11, zamień `py -3.12` na `py -3.11`. Plik `icon.ico` umieść obok `AudioKeeper.py`, aby aplikacja mogła użyć własnej ikony okna.

## Pierwsza konfiguracja

1. Uruchom AudioKeepera i odtwórz dźwięk. Sprawdź, czy na wykresie pojawia się odczyt.
2. Ustaw wygodną głośność w Windows. W **Ustawienia → Regulacja** wybierz preset, ustaw granice pasma ręcznie albo użyj opcji **Kalibruj z bieżącego poziomu** podczas odtwarzania typowego materiału.
3. Ustaw **Minimum** i **Maksimum** w sekcji **Głośność Windows**. To granice działania automatyki na suwaku systemowym, a nie granice wykresu.
4. Kliknij **Włącz automatykę**. Jeśli program ma tylko ściszać, wyłącz opcję **Pozwalaj podgłaśniać**.
5. Aby wrócić do samego pomiaru, kliknij **Wyłącz automatykę**. Jeśli włączono przywracanie głośności, aplikacja spróbuje przywrócić poziom sprzed aktywacji.

### Jak czytać wykres

| Odczyt | Co oznacza |
| --- | --- |
| Poziom dźwięku | Wygładzony odczyt wyświetlany na wykresie w punktach. Nie jest to procent głośności Windows. |
| Głośność Windows | Aktualna pozycja systemowego suwaka głośności, podana w procentach. |
| Pozycja w paśmie | Wartość względna: `−1` odpowiada dolnej granicy, `0` środkowi, a `+1` górnej granicy pasma. |

W **Ustawienia → Wykres** możesz włączyć przebieg w lewo, zmienić długość historii, dopasować skalę do pasma i ustawić płynność odczytu. Przy otwartym panelu kółko myszy przewija ustawienia zamiast zmieniać wartości pól lub skalę wykresu.

W **Ustawienia → Audio** możesz wybrać punkt pomiaru względem suwaka Windows oraz sprawdzić urządzenie i odczyty diagnostyczne.

## Budowanie pojedynczego pliku EXE

Na Windowsie, w tym samym środowisku `.venv`, w którym działa wersja źródłowa, uruchom:

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller --clean --onefile --windowed --name AudioKeeper --icon ".\icon.ico" --add-data "icon.ico:." --collect-all pyaudiowpatch ".\AudioKeeper.py"
```

Wynik: `dist\AudioKeeper.exe`.

Przed udostępnieniem skopiuj sam plik `.exe` poza katalog projektu i sprawdź, czy aplikacja się uruchamia, wykres reaguje na odtwarzany dźwięk, a zmienione ustawienia pozostają po ponownym uruchomieniu.

## Konfiguracja i logi

| Plik | Ścieżka |
| --- | --- |
| Ustawienia | `%LOCALAPPDATA%\AudioLevelKeeper\config.json` |
| Log aplikacji | `%LOCALAPPDATA%\AudioLevelKeeper\app_v4.log` |

Wersje `.py` i `.exe` uruchamiane na tym samym koncie Windows korzystają z tej samej konfiguracji. Przeniesienie lub podmiana `.exe` nie usuwa ustawień. Sam stan automatyki nie jest zapisywany — po ponownym uruchomieniu aplikacja zaczyna od pomiaru, bez automatycznego sterowania głośnością.

Aby otworzyć folder konfiguracji i logów:

```powershell
explorer "$env:LOCALAPPDATA\AudioLevelKeeper"
```

## Rozwiązywanie problemów

| Objaw | Co sprawdzić |
| --- | --- |
| Okno działa, ale wykres nie reaguje | Odtwórz dźwięk, sprawdź wyciszenie i upewnij się, że Windows kieruje dźwięk na właściwe wyjście. Sprawdź urządzenie w **Ustawienia → Audio**. |
| Wyjście działa w trybie przestrzennym lub wielokanałowym | Ustaw w Windows konfigurację **stereo** albo **mono** i uruchom aplikację ponownie. |
| Automatyka nie podgłaśnia | Sprawdź opcję **Pozwalaj podgłaśniać**, górny limit głośności Windows oraz to, czy dźwięk nie jest traktowany jako cisza. |
| Po uruchomieniu `.exe` nie pojawia się okno | Zamknij poprzednią instancję. Jeśli problem się powtarza, sprawdź `app_v4.log` albo przebuduj aplikację z `--console` zamiast `--windowed` i uruchom z PowerShella. |
| Ustawienia nie wracają po ponownym uruchomieniu | Sprawdź, czy `config.json` powstaje na aktualnym koncie Windows i czy log nie zawiera błędu zapisu. |

Przy zgłaszaniu błędu podaj wersję Windows, nazwę urządzenia wyjściowego, sposób uruchomienia (`.py` lub `.exe`), kroki odtworzenia problemu i odpowiedni fragment logu. Przed publikacją logu usuń z niego prywatne dane.
