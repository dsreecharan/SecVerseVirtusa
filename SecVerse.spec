import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

site_packages = Path(r'.venv/Lib/site-packages')
cuda = [(str(path), str(path.parent.relative_to(site_packages)))
        for path in (site_packages / 'nvidia').glob('*/*/*.dll')]
metadata = ['tokenizers', 'huggingface-hub', 'faster-whisper', 'piper-tts', 'openwakeword',
            'onnxruntime', 'ctranslate2', 'pypdfium2', 'sounddevice', 'pydantic']
data = [('config/models.json', 'config'), ('config/rxnorm-ingredients.txt', 'config'),
        ('assets/ui/lucide', 'assets/ui/lucide'),
        ('assets/wakeword', 'assets/wakeword'),
        ('app/hospital_inbox.html', 'app'), ('app/hospital_inbox.css', 'app'), ('app/hospital_inbox.js', 'app')]
for module in ('piper_tts', 'pypdfium2_raw'):
    data += collect_data_files(module)
for package in metadata:
    data += copy_metadata(package)
hidden = ['pywebrtc_audio', 'pywebrtc_audio._webrtc_audio']

analysis = Analysis(
    ['app/main.py'],
    pathex=['.'],
    binaries=cuda,
    datas=data,
    hiddenimports=hidden,
    excludes=['matplotlib', 'pandas', 'torch', 'torchvision', 'transformers', 'spacy', 'thinc', 'tensorflow', 'IPython'],
)
archive = PYZ(analysis.pure)
program = EXE(archive, analysis.scripts, [], exclude_binaries=True, name='SecVerse',
              console=os.environ.get('SECVERSE_PACKAGE_CONSOLE') == '1', upx=False)
bundle = COLLECT(program, analysis.binaries, analysis.datas, name='SecVerse', upx=False)
