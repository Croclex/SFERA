# Версия прошивки: номер из файла VERSION в корне репозитория + короткий хеш
# коммита (и «+dirty», если есть незакоммиченные изменения). Пишется в
# include/version.h (макрос SFERA_VERSION): печатается при старте и в `info`.
# Заголовок, а не флаг компиляции: при новом коммите пересобирается только
# main.cpp, а не вся прошивка с библиотекой нейросети.
Import("env")  # noqa: F821

import os
import subprocess

proj = env.subst("$PROJECT_DIR")  # noqa: F821
with open(os.path.join(proj, "VERSION"), encoding="utf-8") as f:
    version = f.read().strip()


def git(*args: str) -> str:
    try:
        return subprocess.check_output(["git", *args], cwd=proj, stderr=subprocess.DEVNULL, text=True).strip()
    except Exception:
        return ""


commit = git("rev-parse", "--short", "HEAD")
if commit:
    dirty = "+dirty" if git("status", "--porcelain", "--untracked-files=no") else ""
    full = f"{version} ({commit}{dirty})"
else:
    full = version
print(f"SFERA: версия {full}")

header = os.path.join(proj, "include", "version.h")
content = ("#pragma once\n// Сгенерировано scripts/version.py — не редактировать вручную.\n"
           f'#define SFERA_VERSION "{full}"\n'
           f'#define SFERA_VERSION_NUM "{version}"\n')
old = None
if os.path.exists(header):
    with open(header, encoding="utf-8") as f:
        old = f.read()
if old != content:  # не трогаем файл без изменений, чтобы не было лишней пересборки
    with open(header, "w", encoding="utf-8") as f:
        f.write(content)
