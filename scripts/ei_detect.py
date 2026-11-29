# Находит экспортированную библиотеку Edge Impulse в lib/ и генерирует
# include/ei_model.h. Если модели нет, прошивка собирается в тестовом режиме.
Import("env")  # noqa: F821  (PlatformIO SCons)

import glob
import os

proj = env.subst("$PROJECT_DIR")  # noqa: F821
headers = sorted(glob.glob(os.path.join(proj, "lib", "*", "src", "*_inferencing.h")))
shim_path = os.path.join(proj, "include", "ei_model.h")

if headers:
    name = os.path.basename(headers[0])
    content = (
        "#pragma once\n"
        "// Сгенерировано scripts/ei_detect.py — не редактировать вручную.\n"
        "#define SFERA_USE_EI 1\n"
        f"#include <{name}>\n"
    )
    print(f"SFERA: модель Edge Impulse найдена: {name}")

    # Assembly-файлы esp-dsp внутри SDK подключают заголовки без пути
    # (#include "dsps_fft2r_platform.h"): добавляем их папки в include path.
    lib_src = os.path.dirname(headers[0])
    dsp = os.path.join(lib_src, "edge-impulse-sdk", "porting", "espressif", "esp-dsp", "modules")
    extra = [lib_src] + sorted(glob.glob(os.path.join(dsp, "*", "include")))
    # Ассемблер не получает include-флаги ядра Arduino, а esp-dsp нужен
    # xtensa/config/core-*.h конкретного чипа (ESP32-S3).
    libs_dir = env.PioPlatform().get_package_dir("framework-arduinoespressif32-esp32s3-libs")  # noqa: F821
    if libs_dir:
        extra.append(os.path.join(libs_dir, "include", "xtensa", "esp32s3", "include"))
    env.Append(CPPPATH=extra)  # noqa: F821
    # FFT через ассемблерный esp-dsp под PlatformIO давал признаки MFCC, не
    # совпадающие со Studio (модель на плате путала речь с шумом). Используем
    # переносимую реализацию FFT из SDK: медленнее, но совпадает со Studio.
    env.Append(CPPDEFINES=[("EIDSP_USE_ESP_DSP", 0)])  # noqa: F821
    # То же для ассемблерных ядер нейросети ESP-NN: эталонные ядра TFLite на C.
    env.Append(CPPDEFINES=[("EI_CLASSIFIER_TFLITE_ENABLE_ESP_NN", 0)])  # noqa: F821
else:
    content = (
        "#pragma once\n"
        "// Сгенерировано scripts/ei_detect.py — не редактировать вручную.\n"
        "// Модель Edge Impulse не найдена в lib/: тестовый режим.\n"
        "#define SFERA_USE_EI 0\n"
    )
    print("SFERA: модель Edge Impulse не найдена, сборка в тестовом режиме")

old = None
if os.path.exists(shim_path):
    with open(shim_path, encoding="utf-8") as f:
        old = f.read()
if old != content:
    with open(shim_path, "w", encoding="utf-8") as f:
        f.write(content)
