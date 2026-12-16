import os
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata

metadata = ['torch', 'transformers', 'tokenizers', 'huggingface-hub', 'safetensors',
            'litert-lm-api', 'piper-tts', 'openwakeword', 'onnxruntime', 'pypdfium2',
            'sounddevice', 'pydantic', 'pywebrtc-audio', 'sentencepiece']
data = [('config/models.json', 'config'), ('config/rxnorm-ingredients.txt', 'config'),
        ('assets/ui/lucide', 'assets/ui/lucide')]
for module in ('piper_tts', 'pypdfium2_raw', 'transformers', 'litert_lm'):
    data += collect_data_files(module)
for package in metadata:
    data += copy_metadata(package)
hidden = collect_submodules('transformers.models.lasr')
hidden += ['sentencepiece', 'torchaudio', 'pywebrtc_audio._webrtc_audio']
native = collect_dynamic_libs('litert_lm') + collect_dynamic_libs('pywebrtc_audio')

analysis = Analysis(
    ['app/main.py'],
    pathex=['.'],
    binaries=native,
    datas=data,
    hiddenimports=hidden,
    excludes=['matplotlib', 'pandas', 'torchvision', 'tensorflow', 'IPython', 'spacy', 'cv2'],
)
archive = PYZ(analysis.pure)
program = EXE(archive, analysis.scripts, [], exclude_binaries=True, name='SecVerse',
              console=os.environ.get('SECVERSE_PACKAGE_CONSOLE') == '1', upx=False)
bundle = COLLECT(program, analysis.binaries, analysis.datas, name='SecVerse', upx=False)
