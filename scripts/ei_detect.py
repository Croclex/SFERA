# Находит экспортированную библиотеку Edge Impulse в lib/ и генерирует
# include/ei_model.h. Если модели нет, прошивка собирается в тестовом режиме.
Import("env")  # noqa: F821  (PlatformIO SCons)

import glob
import os


def patch_esp_nn(lib_src: str) -> None:
    """Отключает в экспорте Edge Impulse ассемблерный вариант ESP-NN для S3.

    Правится сам экспорт, потому что макросы выводятся из
    CONFIG_IDF_TARGET_ESP32S3 (sdkconfig ядра), а его флагом сборки не
    переопределить. Повторный запуск ничего не меняет; новый экспорт
    правится при первой сборке.
    """
    sdk = os.path.join(lib_src, "edge-impulse-sdk")
    patches = [
        # esp_nn.h выбирает esp_nn_esp32s3.h (ассемблер) → generic_opt (C)
        (os.path.join(sdk, "porting", "espressif", "ESP-NN", "include", "esp_nn.h"),
         "#ifdef CONFIG_IDF_TARGET_ESP32S3\n#define ARCH_ESP32_S3 1\n#endif",
         "/* SFERA: ассемблерные ядра ESP32-S3 отключены (scripts/ei_detect.py) */"),
        # Без этого макроса EON-модель берёт арену под C-ядра (~9 КБ), а не
        # под ассемблерные (~47 КБ внутренней памяти)
        (os.path.join(sdk, "classifier", "ei_classifier_config.h"),
         "#define EI_CLASSIFIER_TFLITE_ENABLE_ESP_NN_S3      1",
         "/* SFERA: EI_CLASSIFIER_TFLITE_ENABLE_ESP_NN_S3 отключён (scripts/ei_detect.py) */"),
    ]
    for path, old, new in patches:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if new in text:
            continue
        if old not in text:
            raise SystemExit(f"SFERA: в {path} не найден фрагмент для правки ESP-NN — "
                             "новая версия SDK Edge Impulse, проверьте scripts/ei_detect.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text.replace(old, new))
        print(f"SFERA: ESP-NN без ассемблера S3: {os.path.relpath(path, lib_src)}")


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
    # Нейросеть: ESP-NN включён, но без ассемблерных ядер под ESP32-S3. Они на
    # этой сборке дают мусорные оценки (на живом наборе совпало 36 клипов из
    # 216), а эталонные ядра TFLite слишком медленные: сеть на 17 классов
    # считалась 540 мс при шаге 500 мс. Оптимизированные C-ядра ESP-NN дают
    # оценки бит в бит как эталонные и считают ту же сеть за ~48 мс.
    patch_esp_nn(lib_src)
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
