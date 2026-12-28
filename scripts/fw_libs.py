# Встроенные библиотеки ядра Arduino 3.x подключают друг друга (LittleFS → FS,
# WiFi → Network), но в их library.properties нет поля depends, и LDF
# PlatformIO в этом проекте такие вложенные зависимости не находит: LittleFS
# не компилируется без FS.h. Добавляем папки этих библиотек в общий include
# path — его наследуют и сборки самих библиотек. Компилируются и линкуются они
# через lib_deps в platformio.ini.
Import("env")  # noqa: F821

import os

FW_LIBS = ["FS", "Network", "LittleFS", "WiFi", "Preferences", "HTTPClient", "NetworkClientSecure",
           "WebServer", "DNSServer", "ESPmDNS", "AsyncUDP", "Update"]

fw = env.PioPlatform().get_package_dir("framework-arduinoespressif32")  # noqa: F821
if fw:
    env.Append(CPPPATH=[os.path.join(fw, "libraries", name, "src") for name in FW_LIBS])  # noqa: F821
