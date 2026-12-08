# Svit Editor — сторонні моделі й бібліотеки

Моделі (завантажуються на комп'ютер користувача з офіційних сторінок, коли вперше потрібні):

| Модель | Автор | Ліцензія |
|---|---|---|
| Whisper (small, medium, large-v3, large-v3-turbo) у форматі faster-whisper | OpenAI; конвертація SYSTRAN, Mobius Labs | MIT |
| Parakeet TDT 0.6B v3 (ONNX) | NVIDIA; ONNX-експорт istupakov — https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3 | CC BY 4.0 — https://creativecommons.org/licenses/by/4.0/ |
| w2v-bert-2.0-uk («лінійка», ONNX int8) | Yehor Smoliakov — https://huggingface.co/Yehor/w2v-bert-2.0-uk; конвертація в ONNX — Svit Editor, ваги не змінено | Apache 2.0 |
| Silero VAD (у складі faster-whisper) | Silero Team | MIT |
| UltraFace RFB-320 (детектор облич для «Зачіпки») | Linzaer — https://github.com/Linzaer/Ultra-Light-Fast-Generic-Face-Detector-1MB | MIT |
| SSD MobileNet v1 (люди й предмети для «Зачіпки», ONNX Model Zoo) | TensorFlow Object Detection API; https://github.com/onnx/models | Apache 2.0 |

Бібліотеки: faster-whisper, CTranslate2, onnxruntime, onnx-asr (MIT); PyAV, numpy, pywebview (BSD); Pillow (MIT-CMU);
tokenizers, huggingface_hub (Apache 2.0); certifi, tqdm (MPL 2.0); anthropic, curl_cffi (MIT); yt-dlp (Unlicense).
