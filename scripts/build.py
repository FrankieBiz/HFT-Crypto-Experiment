"""Build a deterministic standard-library Python zip application, without downloads."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT=Path(__file__).resolve().parents[1]
ENTRY='''import sys
from importlib import import_module

commands = {'intraday': 'quant_intraday', 'control': 'quant_control', 'local': 'quant_local'}
if len(sys.argv) < 2 or sys.argv[1] not in commands:
    print('Usage: python3 quant-system.pyz {intraday|control|local} COMMAND [OPTIONS]', file=sys.stderr)
    sys.exit(2)
package = commands[sys.argv.pop(1)]
sys.exit(import_module(package + '.__main__').main())
'''


def build(destination):
    # Only explicit source packages are included; no local data, journals or secrets.
    sources={'__main__.py':ENTRY.encode()}
    for package in ('quant_intraday', 'quant_common', 'quant_control', 'quant_local'):
        for path in sorted((ROOT/package).glob('*.py')):
            sources[f'{package}/{path.name}']=path.read_bytes()
    buffer=io.BytesIO()
    with ZipFile(buffer,'w',compression=ZIP_DEFLATED,compresslevel=9) as archive:
        for name,content in sorted(sources.items()):
            info=ZipInfo(name,date_time=(1980,1,1,0,0,0))
            info.compress_type=ZIP_DEFLATED
            info.external_attr=0o100644<<16
            archive.writestr(info,content,compresslevel=9)
    content=buffer.getvalue()
    destination.parent.mkdir(parents=True,exist_ok=True)
    temporary=destination.with_suffix('.tmp')
    try:
        with temporary.open('wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary,destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {'artifact':str(destination),'sha256':hashlib.sha256(content).hexdigest(),
            'source_files':len(sources),'runtime_dependencies':{'offline':'Python standard library','live_capture':'websockets==15.0.1'}}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path,default=ROOT/'dist/quant-system.pyz')
    print(json.dumps(build(parser.parse_args().output),indent=2))
