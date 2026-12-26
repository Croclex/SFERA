#!/usr/bin/env python3
"""Синтезирует фразы из commands.yaml разными голосами (этап 2, шаг 1).

Голоса (всё офлайн, модели скачиваются один раз в .cache/tts/):
  silero  — Silero TTS v4_ru: aidar, baya, kseniya, xenia, eugene и
            «random» (случайный новый голос на каждый вызов);
            темп и высота тона через SSML.
  piper   — Piper: ru_RU irina, denis, dmitri, ruslan; темп через length_scale.

Результат — чистые клипы без шума и реверберации, 16 кГц моно, тишина
по краям обрезана: ml/synth/raw/<класс>/<класс>.<движок>-<голос>-<вариант>-p<NN>.wav
Готовые файлы повторно не синтезируются, поэтому скрипт можно прерывать
и перезапускать, а после правки commands.yaml досинтезируется только новое.

Дальше: tools/augment_synth.py (аугментация) и/или tools/replay_record.py
(переозвучка через микрофон платы).

  .venv-tts/bin/python tools/synth_tts.py                  # все классы
  .venv-tts/bin/python tools/synth_tts.py -c bt_on bt_off  # только эти
  .venv-tts/bin/python tools/synth_tts.py --engines piper  # без Silero

Лицензии: Silero — CC BY-NC-SA 4.0 (только некоммерческое использование),
голоса Piper — см. карточки моделей на huggingface.co/rhasspy/piper-voices.
"""

import argparse
import math
import os
import random
import shutil
import ssl
import sys
import time
import urllib.request

import numpy as np
from scipy.signal import resample_poly

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sfera_cfg import RATE, ROOT, load_commands, speech_bounds, synth_classes, write_wav  # noqa: E402

CACHE = os.path.join(ROOT, ".cache", "tts")

SILERO_URL = "https://models.silero.ai/models/tts/ru/v4_ru.pt"
SILERO_SPEAKERS = ["aidar", "baya", "kseniya", "xenia", "eugene"]
SILERO_RATES = ["slow", "medium", "fast"]
SILERO_PITCHES = ["low", "medium", "high"]
SILERO_RANDOM_VOICES = 12  # вызовов со speaker="random" на фразу

PIPER_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/{v}/medium/ru_RU-{v}-medium.onnx"
PIPER_VOICES = ["irina", "denis", "dmitri", "ruslan"]
PIPER_LENGTHS = [0.8, 0.95, 1.1, 1.25]  # >1 — медленнее
PIPER_TAKES = 2  # дублей на темп (шум модели делает их разными)


def download(url: str, path: str) -> str:
    if os.path.exists(path):
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    print(f"скачиваю {url}")
    tmp = path + ".part"
    # Python из PlatformIO не видит системные сертификаты: берём certifi
    import certifi
    ctx = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(url, context=ctx) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    os.replace(tmp, path)
    return path


def to_16k(x: np.ndarray, sr: int) -> np.ndarray:
    g = math.gcd(sr, RATE)
    return resample_poly(x.astype(np.float64), RATE // g, sr // g).astype(np.float32)


def finish(x: np.ndarray) -> np.ndarray | None:
    """Обрезка тишины (оставляем 60 мс) и нормализация пика до −3 дБ."""
    b = speech_bounds(x, rel_db=-40)
    if b is None:
        return None
    pad = RATE * 60 // 1000
    x = x[max(0, b[0] - pad): b[1] + pad]
    return x / (np.abs(x).max() + 1e-9) * 32767 * 0.7


# --- Движки -----------------------------------------------------------------
# Каждый движок отдаёт список вариантов (тег, параметры) и функцию синтеза.

class Silero:
    name = "silero"

    def __init__(self) -> None:
        import torch
        torch.set_num_threads(max(1, os.cpu_count() or 1))
        path = download(SILERO_URL, os.path.join(CACHE, "silero_v4_ru.pt"))
        self.model = torch.package.PackageImporter(path).load_pickle("tts_models", "model")
        self.model.to(torch.device("cpu"))

    def variants(self) -> list[tuple[str, dict]]:
        out = []
        for sp in SILERO_SPEAKERS:
            for r in SILERO_RATES:
                for p in SILERO_PITCHES:
                    out.append((f"{sp}-{r[0]}{p[0]}", {"speaker": sp, "rate": r, "pitch": p}))
        return out + self.random_variants(SILERO_RANDOM_VOICES)

    @staticmethod
    def random_variants(n: int) -> list[tuple[str, dict]]:
        rnd = random.Random(1)
        return [(f"rnd{k:02d}", {"speaker": "random", "rate": rnd.choice(SILERO_RATES),
                                 "pitch": rnd.choice(SILERO_PITCHES)}) for k in range(n)]

    def synth(self, text: str, v: dict) -> np.ndarray:
        ssml = f'<speak><prosody rate="{v["rate"]}" pitch="{v["pitch"]}">{text}</prosody></speak>'
        audio = self.model.apply_tts(ssml_text=ssml, speaker=v["speaker"], sample_rate=48000,
                                     put_accent=True, put_yo=True)
        return to_16k(audio.numpy() * 32767, 48000)


class Piper:
    name = "piper"

    def __init__(self) -> None:
        from piper import PiperVoice
        self.voices = {}
        for v in PIPER_VOICES:
            onnx = download(PIPER_URL.format(v=v), os.path.join(CACHE, f"ru_RU-{v}-medium.onnx"))
            download(PIPER_URL.format(v=v) + ".json", onnx + ".json")
            self.voices[v] = PiperVoice.load(onnx)

    def variants(self) -> list[tuple[str, dict]]:
        out = []
        for v in PIPER_VOICES:
            for ls in PIPER_LENGTHS:
                for t in range(PIPER_TAKES):
                    out.append((f"{v}-l{int(ls * 100)}t{t}", {"voice": v, "length": ls,
                                                            "noise": 0.5 + 0.3 * t}))
        return out

    def synth(self, text: str, v: dict) -> np.ndarray:
        from piper import SynthesisConfig
        cfg = SynthesisConfig(length_scale=v["length"], noise_scale=v["noise"], noise_w_scale=v["noise"])
        voice = self.voices[v["voice"]]
        chunks = list(voice.synthesize(text.replace("+", ""), syn_config=cfg))
        pcm = np.concatenate([np.frombuffer(c.audio_int16_bytes, dtype=np.int16) for c in chunks])
        return to_16k(pcm.astype(np.float32), chunks[0].sample_rate)


ENGINES = {"silero": Silero, "piper": Piper}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--classes", nargs="*", help="только эти классы (по умолчанию все)")
    ap.add_argument("--engines", default="silero,piper", help="через запятую: silero,piper")
    ap.add_argument("--out", default=os.path.join(ROOT, "ml", "synth", "raw"))
    ap.add_argument("--max-per-class", type=int, default=600,
                    help="потолок клипов на класс (× weight). Если фраз много, каждая получает "
                         "случайную часть голосов и вариантов")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--new-voices", type=int, default=0, metavar="N",
                    help="только N новых случайных голосов Silero (сверх обычных, без Piper): "
                         "свежие исходники для класса, где обычные уже использованы")
    ap.add_argument("--from-phrase", type=int, default=0,
                    help="только фразы класса с этого номера (новые, дописанные в конец), "
                         "бюджет --max-per-class делится между ними")
    args = ap.parse_args()

    cfg = load_commands()
    window = cfg["window_ms"] / 1000
    classes = synth_classes(cfg, args.classes)
    if args.new_voices:
        silero = Silero()
        combos = [(silero, tag, v) for tag, v in silero.random_variants(SILERO_RANDOM_VOICES + args.new_voices)
                  [SILERO_RANDOM_VOICES:]]
    else:
        engines = [ENGINES[e.strip()]() for e in args.engines.split(",") if e.strip()]
        combos = [(e, tag, v) for e in engines for tag, v in e.variants()]
    print(f"голосов и вариантов на фразу: {len(combos)}; классов: {len(classes)}")

    t0 = time.time()
    made = skipped = 0
    too_long: dict[str, float] = {}
    for label, c in classes.items():
        phrases = c["phrases"]
        budget = args.max_per_class * c["weight"]
        todo = list(enumerate(phrases))[args.from_phrase:]
        if not todo:
            continue
        per_phrase = min(len(combos), max(1, budget // len(todo)))
        for pi, text in todo:
            rnd = random.Random(f"{args.seed}-{label}-{pi}")
            chosen = combos if per_phrase == len(combos) else rnd.sample(combos, per_phrase)
            for e, tag, v in chosen:
                path = os.path.join(args.out, label, f"{label}.{e.name}-{tag}-p{pi:02d}.wav")
                if os.path.exists(path):
                    skipped += 1
                    continue
                try:
                    x = finish(e.synth(text, v))
                except Exception as ex:  # редкие сбои движка на отдельной фразе
                    print(f"  ⚠ {label} «{text}» {e.name}-{tag}: {ex}")
                    continue
                if x is None:
                    print(f"  ⚠ {label} «{text}» {e.name}-{tag}: пустой звук")
                    continue
                dur = len(x) / RATE
                if dur > window - 0.15:
                    too_long[text] = max(too_long.get(text, 0), dur)
                write_wav(path, x)
                made += 1
            print(f"{label:16s} p{pi:02d} «{text}»: {len(chosen)} вариантов")

    print(f"\nсоздано {made}, уже было {skipped}, за {time.time() - t0:.0f} с → {args.out}/")
    if too_long:
        print(f"\n⚠ Фразы длиннее окна модели ({window:.1f} с) на медленных вариантах. "
              "Эти клипы augment_synth.py пропустит:")
        for t, d in sorted(too_long.items(), key=lambda kv: -kv[1]):
            print(f"   {d:.2f} с  «{t}»")


if __name__ == "__main__":
    main()
