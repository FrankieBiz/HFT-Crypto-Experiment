"""Build a deterministic standard-library Python zip application, without downloads."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    'quant_core', 'quant_research', 'quant_control', 'quant_local', 'quant_data',
    'quant_view', 'quant_session', 'quant_economics', 'quant_microstructure',
    'quant_evidence', 'quant_execution', 'quant_broker', 'quant_app',
)
COMMANDS = (
    'research', 'control', 'local', 'data', 'view', 'session',
    'economics', 'evidence', 'microstructure', 'execution', 'broker', 'app',
)
ENTRY = '''import sys
COMMANDS = {
    'research': 'quant_research.__main__',
    'control': 'quant_control.__main__',
    'local': 'quant_local.__main__',
    'data': 'quant_data.__main__',
    'view': 'quant_view.__main__',
    'session': 'quant_session.__main__',
    'economics': 'quant_economics.__main__',
    'evidence': 'quant_evidence.__main__',
    'microstructure': 'quant_microstructure.__main__',
    'execution': 'quant_execution.__main__',
    'broker': 'quant_broker.__main__',
    'app': 'quant_app.__main__',
}
if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
    print('Usage: python3 quant-system.pyz {' + '|'.join(COMMANDS) + '} [OPTIONS]', file=sys.stderr)
    sys.exit(2)
command = sys.argv.pop(1)
module = __import__(COMMANDS[command], fromlist=['main'])
sys.exit(module.main())
'''


def build(destination):
    # Only explicit source packages and app assets are included; no local data or secrets.
    sources = {'__main__.py': ENTRY.encode()}
    for package in PACKAGES:
        pkg_root = ROOT / package
        for path in sorted(pkg_root.rglob('*.py')):
            rel = path.relative_to(ROOT).as_posix()
            sources[rel] = path.read_bytes()
    assets_dir = ROOT / 'quant_app/assets'
    if assets_dir.is_dir():
        for path in sorted(assets_dir.iterdir()):
            if path.is_file():
                sources[f'quant_app/assets/{path.name}'] = path.read_bytes()
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, content in sorted(sources.items()):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compresslevel=9)
    content = buffer.getvalue()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix('.tmp')
    try:
        with temporary.open('wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {'artifact': str(destination), 'sha256': hashlib.sha256(content).hexdigest(),
            'source_files': len(sources), 'runtime_dependencies': 'Python standard library'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=ROOT / 'dist/quant-system.pyz')
    print(json.dumps(build(parser.parse_args().output), indent=2))
