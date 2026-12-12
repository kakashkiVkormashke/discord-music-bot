"""Install verified, public CPU assets at image build time. No downloads in Discord."""
import hashlib
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path('/opt/muzon')
HF = 'https://huggingface.co/'
PIPER = HF + 'rhasspy/piper-voices/resolve/5e5cbfd83ff2692b1220d72e3effc4a4a62c6dd7/ru/ru_RU/dmitri/medium/'
VOICE = 'ru_RU-dmitri-medium.onnx'
FILES = {
    'chat.gguf': (
        HF + 'unsloth/Qwen3.5-0.8B-GGUF/resolve/6ab461498e2023f6e3c1baea90a8f0fe38ab64d0/Qwen3.5-0.8B-Q4_K_M.gguf',
        'bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517'),
    VOICE: (PIPER + VOICE, '9ed9941bac7373f2ec1be36627e0e71a349a59ca5522d4363fd50701db05193a'),
    VOICE + '.json': (PIPER + VOICE + '.json', 'c3741c9c1558fc38e902fd80d39155c32a7d019d7d17e3a43eac66b7bd3fbe09'),
    'MODEL_CARD': (PIPER + 'MODEL_CARD', '4da875aca6642bd96f0327705e874cbbcc44bc1790ee1d08b3fc0eb266523e5d'),
}


def fetch(path, url, expected):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response, path.open('wb') as out:
                shutil.copyfileobj(response, out, length=1024**2)
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                    raise ValueError(f'Checksum failed for {path.name}')
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2)


def install():
    ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / 'llama.tar.gz'
        fetch(archive, 'https://github.com/ggml-org/llama.cpp/releases/download/b13171/llama-b13171-bin-ubuntu-x64.tar.gz',
              '9dfd06783e12d2d03db426fa77497f380acea847b8b3ce1c24b9d6b11b401e9b')
        with tarfile.open(archive) as tar:
            tar.extractall(folder, filter='data')
        for path in (Path(folder) / 'llama-b13171').iterdir():
            if path.name == 'llama-completion' or '.so' in path.name or 'LICENSE' in path.name:
                shutil.copy2(path, ROOT / path.name, follow_symlinks=False)
    subprocess.run([ROOT / 'llama-completion', '--version'], check=True, timeout=15)
    for name, (url, checksum) in FILES.items():
        fetch(ROOT / name, url, checksum)


if __name__ == '__main__':
    install()
