"""Точні межі слів і «невидимі» запинки для розмовного відео — лише моделі з вільною ліцензією.

- Parakeet TDT 0.6B v3 (NVIDIA, CC BY 4.0) — розпізнавання мови через onnxruntime (без PyTorch).
- «Лінійка»: українська CTC-модель w2v-bert-2.0-uk (Yehor Smoliakov, Apache 2.0). Текст дає Whisper чи
  Parakeet, а лінійка примусово вирівнює його по звуку (як WhisperX) і бачить звуки, яких у тексті немає:
  «а-а», «е-е», повтор, який розпізнавання «причесало».
"""
import json
import re
from pathlib import Path

import numpy as np

RATE = 16000
HESIT = {"а", "аа", "ааа", "е", "ее", "еее", "и", "ии", "м", "мм", "ммм", "ем", "ам", "хм", "еем", "ам"}


# ------------------------------------------------------------------ Parakeet (NVIDIA, CC BY 4.0)
PARAKEET_REPO = "istupakov/parakeet-tdt-0.6b-v3-onnx"
PARAKEET_FILES = ["config.json", "vocab.txt", "nemo128.onnx", "encoder-model.int8.onnx",
                  "decoder_joint-model.int8.onnx"]
_PK = {}


def parakeet_words(audio, model_dir, providers=None):
    """Слова Parakeet з часом початку (токени з пробілом починають слово). Кінець — початок наступного
    токена; точні межі дасть лінійка."""
    import onnx_asr
    key = str(model_dir)
    if key not in _PK:
        kw = {"quantization": "int8"}
        if providers:
            kw["providers"] = providers
        _PK[key] = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v3", key, **kw).with_timestamps()
    m = _PK[key]
    words, t0 = [], 0.0
    step = 60 * RATE                              # шматками по хвилині з перекриттям 2 с — довгі записи
    pos = 0
    while pos < len(audio):
        chunk = audio[pos:pos + step + 2 * RATE]
        r = m.recognize(chunk.astype(np.float32), sample_rate=RATE)
        base = pos / RATE
        cur = None
        toks = list(zip(r.tokens, r.timestamps))
        for k, (tok, ts) in enumerate(toks):
            t = base + float(ts)
            if pos and t < base + 1.0:            # перекриття з попереднім шматком
                continue
            if pos + step < len(audio) and t >= base + step / RATE + 1.0:
                break
            if tok.startswith(" ") or cur is None:
                if cur:
                    cur["end"] = t
                    words.append(cur)
                cur = {"start": t, "end": t + 0.3, "word": tok.strip()}
            else:
                cur["word"] += tok
        if cur:
            cur["end"] = min(cur["start"] + 0.6, base + len(chunk) / RATE)
            words.append(cur)
        pos += step
    words = [w for w in words if w["word"]]
    for a, b in zip(words, words[1:]):
        a["end"] = min(a["end"], b["start"])
    return words


# ------------------------------------------------------------------ лінійка (w2v-bert-2.0-uk, Apache 2.0)
ALIGN_REPO = "Yehor/w2v-bert-2.0-uk"


class Aligner:
    def __init__(self, model_dir):
        self.dir = Path(model_dir)
        self.vocab = json.loads((self.dir / "vocab.json").read_text(encoding="utf-8"))
        self.inv = {v: k for k, v in self.vocab.items()}
        self.blank = self.vocab.get("<pad>", 0)
        self.sep = self.vocab.get("|")
        self.sess = None
        self.tf = None
        onx = next(iter(sorted(self.dir.glob("*.onnx"), key=lambda p: ("int8" not in p.name, p.name))), None)
        if onx is not None:
            import onnxruntime as ort
            prov = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider") if p in ort.get_available_providers()]
            self.sess = ort.InferenceSession(str(onx), providers=prov)
        else:                                       # для розробки: та сама модель через transformers
            from transformers import AutoModelForCTC, Wav2Vec2BertProcessor
            self.tf = (AutoModelForCTC.from_pretrained(str(self.dir)).eval(),
                       Wav2Vec2BertProcessor.from_pretrained(str(self.dir)))
        self.fe = None

    def _features(self, x):
        """Ознаки як у SeamlessM4TFeatureExtractor (fbank 80 у стилі Kaldi → нормалізація → пари кадрів),
        лише numpy — без transformers. Фільтри й вікно — з svit_fbank.npy / svit_window.npy поруч із моделлю."""
        if self.fe is None:
            self.fe = (np.load(self.dir / "svit_fbank.npy")[0], np.load(self.dir / "svit_window.npy"))
        mel, win = self.fe
        w = np.asarray(x, np.float64) * 32768.0
        n = 1 + (len(w) - 400) // 160
        if n < 2:
            return np.zeros((1, 1, 160), np.float32), np.ones((1, 1), np.int64)
        idx = np.arange(400)[None, :] + 160 * np.arange(n)[:, None]
        fr = w[idx]
        fr = fr - fr.mean(1, keepdims=True)
        fr = np.concatenate([fr[:, :1] * (1 - 0.97), fr[:, 1:] - 0.97 * fr[:, :-1]], axis=1)
        spec = np.abs(np.fft.rfft(fr * win, 512)) ** 2
        feats = np.log(np.maximum(spec @ mel, 1.192092955078125e-07))
        feats = (feats - feats.mean(0)) / np.sqrt(feats.var(0, ddof=1) + 1e-7)
        if len(feats) % 2:
            feats = feats[:-1]
        feats = feats.reshape(len(feats) // 2, 160)
        return feats[None].astype(np.float32), np.ones((1, len(feats)), np.int64)

    def logits(self, audio, win=20.0):
        """Ймовірності літер кожні ~40 мс; шматками по 20 с."""
        out = []
        n = int(win * RATE)
        for i in range(0, len(audio), n):
            x = audio[i:i + n].astype(np.float32)
            if len(x) < 800:
                break
            if self.sess is not None:
                feats, mask = self._features(x)
                inp = {self.sess.get_inputs()[0].name: feats}
                if len(self.sess.get_inputs()) > 1:
                    inp[self.sess.get_inputs()[1].name] = mask
                lg = self.sess.run(None, inp)[0][0]
            else:
                import torch
                m, proc = self.tf
                with torch.no_grad():
                    lg = m(**proc(x, sampling_rate=RATE, return_tensors="pt")).logits[0].numpy()
            out.append(lg)
        L = np.concatenate(out) if out else np.zeros((0, len(self.vocab)), np.float32)
        L = L - L.max(-1, keepdims=True)
        L = L - np.log(np.exp(L).sum(-1, keepdims=True))
        return L, len(audio) / RATE / max(1, len(L))

    def norm(self, w):
        t = str(w).lower().replace("’", "'").replace("ʼ", "'").replace("`", "'")
        return "".join(c for c in t if c in self.vocab and c not in ("|", "<pad>", "<unk>", "-"))

    def greedy(self, L, fr):
        """Що модель чує сама: [(start, end, слово)]."""
        ids = L.argmax(-1)
        out, cur, prev = [], None, -1
        for i, k in enumerate(ids):
            k = int(k)
            if k != prev and k != self.blank:
                ch = self.inv.get(k, "")
                if ch == "|":
                    if cur:
                        out.append(cur)
                    cur = None
                elif ch and ch not in ("<unk>",):
                    if cur is None:
                        cur = [i * fr, (i + 1) * fr, ""]
                    cur[2] += ch
                    cur[1] = (i + 1) * fr
            elif k == prev and cur is not None and k != self.blank:
                cur[1] = (i + 1) * fr
            prev = k
        if cur:
            out.append(cur)
        return [(round(a, 3), round(b, 3), t) for a, b, t in out if t]

    def align(self, L, fr, words):
        """CTC Viterbi: точні межі кожного слова тексту. words — [{start,end,word}]; повертає копії з новим часом
        (слова без літер — без змін). Вирівнюємо вікнами між «якорями», щоб довгі записи не їли пам'ять."""
        out = [dict(w) for w in words]
        idx = [i for i, w in enumerate(out) if self.norm(w["word"])]
        if not idx or len(L) == 0:
            return out
        # вікна ~30 с по словах
        groups, cur = [], [idx[0]]
        for i in idx[1:]:
            if out[i]["start"] - out[cur[0]]["start"] > 30 and len(cur) > 3:
                groups.append(cur)
                cur = []
            cur.append(i)
        groups.append(cur)
        last = 0.0
        for gi, g in enumerate(groups):
            a = max(last, out[g[0]]["start"] - 1.5)
            nxt = out[groups[gi + 1][0]]["start"] if gi + 1 < len(groups) else None
            b = out[g[-1]]["end"] + 1.5
            if nxt is not None:
                b = min(b, nxt + 0.5)
            fa, fb = int(a / fr), min(len(L), int(b / fr) + 1)
            seg = self._viterbi(L[fa:fb], [self.norm(out[i]["word"]) for i in g])
            if seg is None:
                continue
            for i, (s, e) in zip(g, seg):
                if s is not None:
                    out[i]["start"] = round((fa + s) * fr, 3)
                    out[i]["end"] = round((fa + e + 1) * fr, 3)
                    out[i]["cstart"], out[i]["cend"] = out[i]["start"], out[i]["end"]    # де звучать літери
                    out[i]["aligned"] = True
                    last = max(last, out[i]["end"])
        # CTC «спалахує» на літерах — кінець слова тягнемо до наступного (якщо поруч) або на 0,15 с
        al = [w for w in out if w.get("aligned")]
        for w1, w2 in zip(al, al[1:]):
            w1["end"] = round(w2["start"] - 0.02 if w2["start"] - w1["end"] < 0.3 else w1["end"] + 0.15, 3)
        if al:
            al[-1]["end"] = round(al[-1]["end"] + 0.15, 3)
        return out

    def _viterbi(self, L, texts):
        toks, owner = [], []
        for wi, t in enumerate(texts):
            if wi and self.sep is not None:
                toks.append(self.sep)
                owner.append(-1)
            for c in t:
                toks.append(self.vocab[c])
                owner.append(wi)
        T, N = len(L), len(toks)
        if N == 0 or T < N:
            return None
        S = 2 * N + 1                                 # blank, t1, blank, t2, …, blank
        lab = np.full(S, self.blank)
        lab[1::2] = toks
        NEG = -1e30
        dp = np.full(S, NEG)
        dp[0] = L[0, lab[0]]
        dp[1] = L[0, lab[1]]
        bp = np.zeros((T, S), np.int8)                # 0 — з того ж стану, 1 — з попереднього, 2 — через один
        allow2 = np.zeros(S, bool)
        allow2[3::2] = lab[3::2] != lab[1:-2:2]
        for t in range(1, T):
            p0 = dp
            p1 = np.concatenate(([NEG], dp[:-1]))
            p2 = np.concatenate(([NEG, NEG], dp[:-2]))
            p2 = np.where(allow2, p2, NEG)
            st = np.stack([p0, p1, p2])
            k = st.argmax(0)
            dp = st[k, np.arange(S)] + L[t, lab]
            bp[t] = k
        s = S - 1 if dp[S - 1] >= dp[S - 2] else S - 2
        path = np.zeros(T, np.int64)
        for t in range(T - 1, -1, -1):
            path[t] = s
            s -= int(bp[t, s])
        span = [[None, None] for _ in texts]
        for t, st_ in enumerate(path):
            if st_ % 2 == 1:
                wi = owner[st_ // 2]
                if wi >= 0:
                    if span[wi][0] is None:
                        span[wi][0] = t
                    span[wi][1] = t
        return [tuple(x) for x in span]


def fill_gaps(words, heard, min_gap=0.12):
    """Те, що лінійка чує між словами тексту, але розпізнавання не записало: «а», «е-е» — паразит; цілі слова —
    як є (часто це повтор чи фальстарт, який Whisper «причесав»), позначені unheard."""
    ws = sorted(words, key=lambda w: w["start"])
    extra = []
    j = 0
    for a, b, t in heard:
        while j < len(ws) and ws[j]["end"] <= a:
            j += 1
        prev_end = ws[j - 1]["end"] if j else -1.0
        nxt_start = ws[j]["start"] if j < len(ws) else 1e9
        if a >= prev_end - 0.02 and b <= nxt_start + 0.02 and b - a >= 0.06:
            # повністю в проміжку між словами тексту
            if t in HESIT:
                extra.append({"start": a, "end": b, "word": t + "-" + t[-1], "filler": True, "event": "hesit"})
            elif len(t) >= 2 and nxt_start - prev_end >= min_gap:
                extra.append({"start": a, "end": b, "word": t, "unheard": True})
    return sorted(ws + extra, key=lambda w: w["start"])
