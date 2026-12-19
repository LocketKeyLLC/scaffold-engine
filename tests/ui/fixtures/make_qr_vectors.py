"""Reference QR matrices for tests/ui/qr_network.test.mjs, from python-qrcode 7.4.2 (byte mode, fixed mask).

Regenerate (dev only; qrcode is not an engine dependency): pip install qrcode==7.4.2, then
  python tests/ui/fixtures/make_qr_vectors.py > tests/ui/fixtures/qr_vectors.json

python-qrcode, not segno: segno 1.6.1 appends 8 extra zero bits after an already byte-aligned terminator
(write_padding_bits extends by 8 - len % 8 even when that is 8), so its byte-mode codewords differ from ISO 18004's
canonical padding whenever the data leaves room for pad codewords. Both decode the same; the vectors use the
canonical stream.
"""
import json
import sys

import qrcode
from qrcode.util import QRData, MODE_8BIT_BYTE as MODE_8BIT

LEVELS = {"L": qrcode.constants.ERROR_CORRECT_L, "M": qrcode.constants.ERROR_CORRECT_M,
          "Q": qrcode.constants.ERROR_CORRECT_Q, "H": qrcode.constants.ERROR_CORRECT_H}
CASES = [
    ("http://scaffold.local:8000", "M", 1),
    ("http://scaffold.local:8000/ui/", "M", 4),
    ("http://10.44.0.42:8000", "L", 0),
    ("http://scaffold.local:8095/made-up-topic-3168-aaaaaaaaaaaaaaaaaaaaaaaa", "M", 6),
    ("http://scaffold.local:8095/" + "t" * 140, "M", 3),       # version 9: several blocks, version information
    ("http://scaffold.local:8000/ui/#/settings/network?made-up=" + "x" * 230, "Q", 5),   # version 15: 16-bit count
    ("ä café ✓", "H", 2),
    ("http://scaffold.local:8000/ui/", "L", 7),
]
out = []
for text, ecl, mask in CASES:
    q = qrcode.QRCode(version=None, error_correction=LEVELS[ecl], border=0, mask_pattern=mask)
    q.add_data(QRData(text.encode("utf-8"), mode=MODE_8BIT))
    q.make(fit=True)
    rows = ["".join("1" if c else "0" for c in row) for row in q.get_matrix()]
    out.append({"text": text, "ecl": ecl, "mask": mask, "version": q.version, "rows": rows})
json.dump({"generator": "python-qrcode 7.4.2", "cases": out}, sys.stdout, indent=1)
